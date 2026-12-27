"""GitHub issue anti-collision pre-check and WAL-backed claim/linkback sync."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from gateforge.adapters.integrations.github import (
    GitHubAPIError,
    GitHubClient,
    parse_github_repo_id,
    resolve_github_token,
)
from gateforge.core.fsm import TransitionError
from gateforge.core.store import ControlPlaneStore, EpochConflictError
from gateforge.core.wal import ExternalWAL

DEFAULT_IN_PROGRESS_LABELS: tuple[str, ...] = (
    "in-progress",
    "status:in-progress",
    "wip",
)


def _extract_assignees(issue: dict[str, Any]) -> list[str]:
    raw = issue.get("assignees")
    if not isinstance(raw, list):
        return []
    return [str(a["login"]) for a in raw if isinstance(a, dict) and a.get("login")]


def _extract_labels(issue: dict[str, Any]) -> list[str]:
    raw = issue.get("labels")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, dict) and item.get("name"):
            out.append(str(item["name"]))
        elif isinstance(item, str) and item.strip():
            out.append(item.strip())
    return out


def _build_client(client: GitHubClient | None) -> GitHubClient | None:
    if client is not None:
        return client
    token = resolve_github_token()
    if not token:
        return None
    return GitHubClient(token=token)


def check_issue_claim_status(
    *,
    repo_id: str,
    issue_number: int,
    client: GitHubClient | None = None,
    current_login: str | None = None,
    state_root: Path | None = None,
    in_progress_labels: tuple[str, ...] = DEFAULT_IN_PROGRESS_LABELS,
) -> dict[str, Any]:
    """Read-only check whether a GitHub issue is already claimed by someone else."""
    parsed = parse_github_repo_id(repo_id)
    if parsed is None:
        return {"status": "SKIPPED_NON_GITHUB", "issue_number": issue_number}
    from gateforge.routing.config import default_state_root
    from gateforge.routing.quota import check_unscoped_preview
    root = state_root or default_state_root()
    check_unscoped_preview(root)
    gh = _build_client(client)
    if gh is None:
        return {"status": "SKIPPED_NO_AUTH", "issue_number": issue_number}

    owner, repo = parsed
    try:
        check_unscoped_preview(root)
        issue = gh.get_issue(owner, repo, issue_number)
        check_unscoped_preview(root)
        login = current_login or gh.get_authenticated_login()
    except TransitionError:
        raise
    except (GitHubAPIError, OSError, RuntimeError) as exc:
        return {"status": "CHECK_ERROR", "issue_number": issue_number, "error": str(exc)}

    assignees = _extract_assignees(issue)
    labels = _extract_labels(issue)
    others = [a for a in assignees if a.lower() != login.lower()]
    if others:
        return {
            "status": "ISSUE_ALREADY_CLAIMED",
            "issue_number": issue_number,
            "assignees": assignees,
            "labels": labels,
            "warning": f"Issue #{issue_number} is already assigned to {', '.join(others)}. Verify before claiming.",
        }

    in_prog_set = {lbl.lower() for lbl in in_progress_labels}
    active_labels = [lbl for lbl in labels if lbl.lower() in in_prog_set]
    if login.lower() in {a.lower() for a in assignees}:
        return {
            "status": "ALREADY_ASSIGNED_TO_SELF",
            "issue_number": issue_number,
            "assignees": assignees,
            "labels": labels,
        }
    if active_labels:
        return {
            "status": "ISSUE_IN_PROGRESS_LABEL",
            "issue_number": issue_number,
            "assignees": assignees,
            "labels": labels,
            "warning": f"Issue #{issue_number} carries in-progress label(s): {', '.join(active_labels)}.",
        }
    return {
        "status": "CLAIMABLE",
        "issue_number": issue_number,
        "assignees": assignees,
        "labels": labels,
    }


def claim_github_issue(
    *,
    store: ControlPlaneStore,
    run_id: str,
    owner_epoch: int,
    repo_id: str,
    issue_number: int,
    branch_name: str,
    base_branch: str,
    profile: dict[str, Any],
    client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Idempotently claim a GitHub issue (assign + optional label + linkback) via External WAL."""
    gh_cfg = (profile.get("integrations") or {}).get("github") or {}
    if not gh_cfg.get("enabled", False):
        return {"claimed": False, "status": "SKIPPED_GITHUB_DISABLED", "issue_number": issue_number}

    parsed = parse_github_repo_id(repo_id)
    if parsed is None:
        return {"claimed": False, "status": "SKIPPED_NON_GITHUB", "issue_number": issue_number}

    run = store.business_run(run_id)
    if run["repo_id"] != repo_id:
        raise TransitionError("ISSUE_REPOSITORY_MISMATCH")
    store.assert_epoch(run_id, owner_epoch)
    from gateforge.routing.quota import check_store_launch
    def require_current():
        check_store_launch(store)
        current = store.business_run(run_id)
        if current["owner_epoch"] != owner_epoch:
            raise EpochConflictError("Stale issue owner")
        if (current["phase"] not in ("SCOUT","IMPLEMENT") or current["status"] not in ("READY","RUNNING")
                or any(current[k] != run[k] for k in ("phase","status","repo_id","branch_name","active_candidate_id"))
                or current["branch_name"] not in (None, branch_name)):
            raise TransitionError("ISSUE_AUTHORITY_CHANGED")

    require_current()
    gh = _build_client(client)
    if gh is None:
        return {"claimed": False, "status": "SKIPPED_NO_AUTH", "issue_number": issue_number}

    owner, repo = parsed
    default_assignee = gh_cfg.get("default_assignee")
    in_progress_label = gh_cfg.get("in_progress_label")

    try:
        require_current()
        target_assignee = str(default_assignee).strip() if default_assignee else gh.get_authenticated_login()
        require_current()
        issue = gh.get_issue(owner, repo, issue_number)
    except (TransitionError, EpochConflictError):
        raise
    except (GitHubAPIError, OSError, RuntimeError) as exc:
        return {
            "claimed": False,
            "status": "CLAIM_FAILED",
            "issue_number": issue_number,
            "error": str(exc),
        }

    assignees = _extract_assignees(issue)
    others = [a for a in assignees if a.lower() != target_assignee.lower()]
    if others:
        receipt = {
            "claimed": False,
            "status": "ISSUE_ALREADY_CLAIMED",
            "issue_number": issue_number,
            "assignees": assignees,
            "warning": f"Refused to steal issue #{issue_number} already assigned to {', '.join(others)}.",
        }
        store.add_receipt(run_id, owner_epoch, "issue_claim", receipt)
        return receipt

    wal = ExternalWAL(store)
    idem_key = f"issue_claim:{repo_id}:{issue_number}:{run_id}"
    req = {
        "repo_id": repo_id,
        "issue_number": issue_number,
        "assignee": target_assignee,
        "branch_name": branch_name,
        "base_branch": base_branch,
    }

    def _dispatch(_request: dict[str, Any]) -> dict[str, Any]:
        if target_assignee.lower() not in {a.lower() for a in assignees}:
            require_current()
            gh.add_assignees(owner, repo, issue_number, [target_assignee])
        added_label: str | None = None
        if isinstance(in_progress_label, str) and in_progress_label.strip():
            added_label = in_progress_label.strip()
            require_current()
            gh.add_labels(owner, repo, issue_number, [added_label])
        body = (
            f"Status: **In Progress** (claimed by @{target_assignee})\n"
            f"- Working branch: `{branch_name}` (target base: `{base_branch}`)\n"
            f"- Delivery run: `{run_id}`"
        )
        require_current()
        options = {"before_write":require_current} if isinstance(gh, GitHubClient) else {}
        gh.upsert_idempotent_issue_linkback(owner, repo, issue_number, run_id, body, **options)
        return {
            "claimed": True,
            "status": "CLAIMED",
            "issue_number": issue_number,
            "assignee": target_assignee,
            "label_added": added_label,
        }

    try:
        wal_op = wal.execute_with_wal(
            run_id=run_id,
            owner_epoch=owner_epoch,
            op_type="github_issue_sync",
            idempotency_key=idem_key,
            request=req,
            dispatch_fn=_dispatch,
        )
    except (TransitionError, EpochConflictError):
        raise
    except (GitHubAPIError, OSError, RuntimeError) as exc:
        receipt = {
            "claimed": False,
            "status": "CLAIM_FAILED",
            "issue_number": issue_number,
            "error": str(exc),
        }
        store.add_receipt(run_id, owner_epoch, "issue_claim", receipt)
        return receipt

    result = wal_op.get("result") or {
        "claimed": True,
        "status": "CLAIMED",
        "issue_number": issue_number,
        "assignee": target_assignee,
    }
    store.add_receipt(run_id, owner_epoch, "issue_claim", result)
    return result
