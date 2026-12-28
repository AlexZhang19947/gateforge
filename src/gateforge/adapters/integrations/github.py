"""Optional GitHub REST adapter (stdlib urllib only) for PR gates, exact commit_id approval, and idempotent linkback."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from typing import Any

LINKBACK_MARKER = "<!-- issue-sync-linkback -->"


def parse_github_repo_id(repo_id: str) -> tuple[str, str] | None:
    """Parse 'github:owner/repo' into (owner, repo), or return None."""
    if not isinstance(repo_id, str) or not repo_id.startswith("github:"):
        return None
    slug = repo_id[len("github:") :]
    owner, sep, repo = slug.partition("/")
    if not sep or not owner.strip() or not repo.strip():
        return None
    return owner.strip(), repo.strip()


def resolve_github_token() -> str | None:
    """Resolve GitHub token from env vars or logged-in `gh auth token` CLI."""
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and token.strip():
        return token.strip()
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


class GitHubAPIError(RuntimeError):
    """Raised when a GitHub API request fails."""


class GitHubClient:
    """Minimal zero-dependency GitHub REST API client."""

    def __init__(self, *, token: str, api_base: str = "https://api.github.com") -> None:
        self._token = token
        self.api_base = api_base.rstrip("/")

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        url = f"{self.api_base}/{path.lstrip('/')}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "gateforge/1.9",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise GitHubAPIError(f"GitHub {method} {path} failed ({exc.code}): {body[:300]}") from exc

    def find_pr_by_head(self, owner: str, repo: str, head_branch: str) -> dict[str, Any] | None:
        items = self._request("GET", f"/repos/{owner}/{repo}/pulls?state=all&head={owner}:{head_branch}")
        return items[0] if isinstance(items, list) and items else None

    def branch_sha(self, owner: str, repo: str, branch: str) -> str:
        from urllib.parse import quote
        ref = self._request("GET", f"/repos/{owner}/{repo}/git/ref/heads/{quote(branch, safe='/')}")
        return str(ref["object"]["sha"])

    def get_pr(self, owner: str, repo: str, pr_number: int) -> dict[str, Any]:
        return self._request("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}")

    def create_pull_request(
        self,
        owner: str,
        repo: str,
        *,
        head: str,
        base: str,
        title: str,
        body: str = "",
        draft: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            {"head": head, "base": base, "title": title, "body": body, "draft": draft},
        )

    def submit_commit_bound_approval(self, owner: str, repo: str, pr_number: int, commit_id: str, body: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
            {"commit_id": commit_id, "event": "APPROVE", "body": body},
        )

    def squash_merge_pr(self, owner: str, repo: str, pr_number: int, expected_head_sha: str) -> dict[str, Any]:
        return self._request(
            "PUT",
            f"/repos/{owner}/{repo}/pulls/{pr_number}/merge",
            {"merge_method": "squash", "sha": expected_head_sha},
        )

    def get_authenticated_login(self) -> str:
        data = self._request("GET", "/user")
        if not isinstance(data, dict) or not data.get("login"):
            raise GitHubAPIError("Unable to resolve authenticated GitHub login from /user")
        return str(data["login"])

    def get_issue(self, owner: str, repo: str, issue_number: int) -> dict[str, Any]:
        data = self._request("GET", f"/repos/{owner}/{repo}/issues/{issue_number}")
        if not isinstance(data, dict):
            raise GitHubAPIError(f"Unexpected issue payload for {owner}/{repo}#{issue_number}")
        return data

    def add_assignees(
        self, owner: str, repo: str, issue_number: int, assignees: list[str]
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{issue_number}/assignees",
            {"assignees": list(assignees)},
        )

    def add_labels(
        self, owner: str, repo: str, issue_number: int, labels: list[str]
    ) -> Any:
        return self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{issue_number}/labels",
            {"labels": list(labels)},
        )

    def upsert_idempotent_issue_linkback(self, owner: str, repo: str, issue_number: int, run_id: str,
                                         body: str, *, before_write=None) -> dict[str, Any]:
        tag = f"{LINKBACK_MARKER} <!-- run:{run_id} -->"
        full_body = f"{tag}\n{body}"
        existing_id: int | str | None = None
        page = 1
        max_pages = 100
        seen_comment_ids: set[int | str] = set()
        while True:
            if page > max_pages:
                raise GitHubAPIError(
                    f"Comments pagination exceeded {max_pages} pages for {owner}/{repo}#{issue_number}"
                )
            comments = self._request(
                "GET",
                f"/repos/{owner}/{repo}/issues/{issue_number}/comments?per_page=100&page={page}",
            )
            if not isinstance(comments, list):
                raise GitHubAPIError(
                    f"Unexpected comments payload for {owner}/{repo}#{issue_number} (page {page})"
                )
            page_ids: set[int | str] = set()
            for c in comments:
                if isinstance(c, dict):
                    cid = c.get("id")
                    if isinstance(cid, (int, str)):
                        page_ids.add(cid)
                    if tag in str(c.get("body", "")):
                        existing_id = cid
                        break
            if existing_id is not None or len(comments) < 100:
                break
            if page_ids and page_ids.issubset(seen_comment_ids):
                raise GitHubAPIError(
                    f"Stalled comments pagination for {owner}/{repo}#{issue_number} (page {page})"
                )
            seen_comment_ids.update(page_ids)
            page += 1
        if before_write is not None:
            before_write()
        if existing_id is not None:
            return self._request(
                "PATCH",
                f"/repos/{owner}/{repo}/issues/comments/{existing_id}",
                {"body": full_body},
            )
        return self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
            {"body": full_body},
        )
