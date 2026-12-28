"""Regression tests for F3 (issue claim verification & pagination) and F4 (cleanup receipts)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from gateforge.adapters.integrations.github import LINKBACK_MARKER, GitHubClient
from gateforge.contracts.schemas import make_task_contract
from gateforge.core.fsm import RunStateMachine
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL, WALReconcileRequiredError, validate_external_result
from gateforge.ops.closeout import CleanupSafetyError, cleanup_run, validate_cleanup_preconditions
from gateforge.ops.issue_sync import claim_github_issue


def _seed_run(store: ControlPlaneStore, run_id: str) -> dict[str, Any]:
    tc = make_task_contract(
        run_id=run_id,
        project_id="demo",
        repo_id="github:acme/app",
        tier="S",
        risk="normal",
        track="standard",
        task_kind="feature",
        objective="Deliver #77",
        root_cause="Deliver #77",
        acceptance_criteria=[{"id": "AC-1", "desc": "ok", "verify_type": "automated"}],
        expected_paths=[],
    )
    return RunStateMachine(store).start_run(task_contract=tc, routing_snapshot={"track": "standard"})


class TestF3IssueClaimVerification(unittest.TestCase):
    def test_mismatched_issue_number_rejected_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ControlPlaneStore(Path(tmp) / "state.db")
            run = _seed_run(store, "run_f3_mismatch")
            gh = Mock()
            gh.get_authenticated_login.return_value = "dev-a"
            gh.get_issue.return_value = {"number": 999, "assignees": [], "labels": []}

            res = claim_github_issue(
                store=store,
                run_id=run["run_id"],
                owner_epoch=int(run["owner_epoch"]),
                repo_id="github:acme/app",
                issue_number=77,
                branch_name="gateforge/f3",
                base_branch="main",
                profile={"integrations": {"github": {"enabled": True, "in_progress_label": "wip"}}},
                client=gh,
            )
            self.assertFalse(res["claimed"])
            self.assertEqual(res["status"], "CLAIM_FAILED")
            gh.add_assignees.assert_not_called()
            gh.add_labels.assert_not_called()
            gh.upsert_idempotent_issue_linkback.assert_not_called()

    def test_unconfirmed_assign_label_and_comment_never_report_claimed_or_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ControlPlaneStore(Path(tmp) / "state.db")
            run = _seed_run(store, "run_f3_partial")
            gh = Mock()
            gh.get_authenticated_login.return_value = "dev-a"
            gh.get_issue.return_value = {"number": 77, "assignees": [], "labels": []}
            # Original F3 repro shape: wrong issue & missing assignee, empty labels, ok=False comment
            gh.add_assignees.return_value = {"number": 88, "assignees": []}
            gh.add_labels.return_value = []
            gh.upsert_idempotent_issue_linkback.return_value = {"ok": False, "id": 12}

            res = claim_github_issue(
                store=store,
                run_id=run["run_id"],
                owner_epoch=int(run["owner_epoch"]),
                repo_id="github:acme/app",
                issue_number=77,
                branch_name="gateforge/f3",
                base_branch="main",
                profile={"integrations": {"github": {"enabled": True, "in_progress_label": "wip"}}},
                client=gh,
            )
            self.assertFalse(res["claimed"])
            self.assertEqual(res["status"], "CLAIM_UNCONFIRMED")
            self.assertIn("assign", res["error"])
            self.assertIn("label", res["error"])
            self.assertIn("linkback", res["error"])

            ops = ExternalWAL(store).list_ops(run["run_id"])
            self.assertEqual(len(ops), 1)
            self.assertEqual(ops[0]["state"], "UNKNOWN")

    def test_label_failure_alone_prevents_claimed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ControlPlaneStore(Path(tmp) / "state.db")
            run = _seed_run(store, "run_f3_label")
            gh = Mock()
            gh.get_authenticated_login.return_value = "dev-a"
            gh.get_issue.return_value = {"number": 77, "assignees": [], "labels": []}
            gh.add_assignees.return_value = {"number": 77, "assignees": [{"login": "dev-a"}]}
            gh.add_labels.return_value = []
            gh.upsert_idempotent_issue_linkback.return_value = {
                "id": 5,
                "body": f"{LINKBACK_MARKER} <!-- run:{run['run_id']} -->\nhello",
            }

            res = claim_github_issue(
                store=store,
                run_id=run["run_id"],
                owner_epoch=int(run["owner_epoch"]),
                repo_id="github:acme/app",
                issue_number=77,
                branch_name="gateforge/f3",
                base_branch="main",
                profile={"integrations": {"github": {"enabled": True, "in_progress_label": "wip"}}},
                client=gh,
            )
            self.assertFalse(res["claimed"])
            self.assertEqual(res["status"], "CLAIM_UNCONFIRMED")
            self.assertEqual(ExternalWAL(store).list_ops(run["run_id"])[0]["state"], "UNKNOWN")

    def test_wal_rejects_incomplete_claim_result(self) -> None:
        req = {"action": "claim_issue", "issue_number": 77, "assignee": "dev-a", "label": "wip"}
        with self.assertRaises(WALReconcileRequiredError):
            validate_external_result(
                "github_issue_sync",
                {
                    "claimed": True,
                    "status": "CLAIMED",
                    "issue_number": 77,
                    "assignee": "dev-a",
                    "steps": {"assign": "confirmed", "linkback": "confirmed"},
                },
                req,
            )

    def test_linkback_paginates_and_updates_existing_comment_on_page_two(self) -> None:
        client = GitHubClient(token="synthetic")
        page1 = [{"id": i, "body": f"noise {i}"} for i in range(1, 101)]
        target_tag = f"{LINKBACK_MARKER} <!-- run:run_p2 -->"
        page2 = [{"id": 555, "body": f"{target_tag}\nold"}]
        calls: list[tuple[str, str]] = []

        def fake_req(method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
            calls.append((method, path))
            if method == "GET" and path.endswith("&page=1"):
                return page1
            if method == "GET" and path.endswith("&page=2"):
                return page2
            if method == "PATCH":
                return {"id": 555, "body": payload["body"]}
            raise AssertionError(f"Unexpected call: {method} {path}")

        client._request = fake_req  # type: ignore[method-assign]
        res = client.upsert_idempotent_issue_linkback("acme", "app", 77, "run_p2", "new body")
        self.assertEqual(res["id"], 555)
        self.assertEqual(calls[-1], ("PATCH", "/repos/acme/app/issues/comments/555"))


class TestF4CleanupVerification(unittest.TestCase):
    def test_missing_executor_and_wrong_owner_never_report_cleaned(self) -> None:
        # Original F4 repro: owner_run_id="other", no executor callback
        with self.assertRaises(CleanupSafetyError):
            cleanup_run(
                worktree_path=None,
                branch_absorbed=True,
                docker_targets=[{"name": "inert-sample", "id": "cid-1", "state": "stopped", "owner_run_id": "other"}],
                authorized_scopes={"docker"},
            )

        with self.assertRaises(CleanupSafetyError):
            cleanup_run(
                worktree_path=None,
                branch_absorbed=True,
                owner_run_id="run-a",
                docker_targets=[{"name": "inert-sample", "id": "cid-1", "state": "stopped", "owner_run_id": "other"}],
                authorized_scopes={"docker"},
            )

        # Matching owner, no executor -> pending, NOT cleaned
        res = cleanup_run(
            worktree_path=None,
            branch_absorbed=True,
            owner_run_id="run-a",
            docker_targets=[{"name": "inert-sample", "id": "cid-1", "state": "stopped", "owner_run_id": "run-a"}],
            authorized_scopes={"docker"},
            execute_delete_fn=None,
        )
        self.assertEqual(res["cleaned"], [])
        self.assertEqual(res["pending"], ["docker:cid-1"])

    def test_executor_none_return_is_unverified_and_false_is_failed(self) -> None:
        res_unverified = cleanup_run(
            worktree_path=None,
            branch_absorbed=True,
            owner_run_id="run-a",
            docker_targets=[{"name": "c1", "id": "cid-1", "state": "exited", "owner_run_id": "run-a"}],
            authorized_scopes={"docker"},
            execute_delete_fn=lambda _: None,
        )
        self.assertEqual(res_unverified["cleaned"], [])
        self.assertEqual(res_unverified["unverified"], ["docker:cid-1"])

        res_failed = cleanup_run(
            worktree_path=None,
            branch_absorbed=True,
            owner_run_id="run-a",
            docker_targets=[{"name": "c1", "id": "cid-1", "state": "exited", "owner_run_id": "run-a"}],
            authorized_scopes={"docker"},
            execute_delete_fn=lambda _: {"ok": False, "error": "boom"},
        )
        self.assertEqual(res_failed["cleaned"], [])
        self.assertEqual(res_failed["failed"], ["docker:cid-1"])

    def test_readback_confirms_cleanup_and_rejects_auto_remove_or_conflicting_ids(self) -> None:
        calls: list[str] = []
        res_ok = cleanup_run(
            worktree_path=None,
            branch_absorbed=True,
            owner_run_id="run-a",
            docker_targets=[{"name": "c1", "id": "cid-1", "state": "stopped", "owner_run_id": "run-a"}],
            authorized_scopes={"docker"},
            execute_delete_fn=lambda key: (calls.append(key), True)[1],
            verify_deleted_fn=lambda key: key == "docker:cid-1",
        )
        self.assertEqual(calls, ["docker:cid-1"])
        self.assertEqual(res_ok["cleaned"], ["docker:cid-1"])

        bad = validate_cleanup_preconditions(
            worktree_path=None,
            branch_absorbed=True,
            owner_run_id="run-a",
            docker_targets=[
                {"name": "dup", "id": "cid-1", "state": "stopped", "owner_run_id": "run-a"},
                {"name": "dup", "id": "cid-2", "state": "stopped", "owner_run_id": "run-a", "auto_remove": True},
            ],
        )
        self.assertFalse(bad.safe)
        self.assertTrue(any("conflicting ids" in r for r in bad.reasons))
        self.assertTrue(any("auto-removes" in r for r in bad.reasons))


if __name__ == "__main__":
    unittest.main()
