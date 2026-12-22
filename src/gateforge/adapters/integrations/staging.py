"""Optional Staging HTTP version & artifact digest probe (stdlib urllib only)."""

from __future__ import annotations

import json
import urllib.request
from typing import Any


def fetch_deployment_probe(version_url: str, *, timeout_seconds: float = 15.0) -> dict[str, Any]:
    """Fetch JSON version/artifact metadata from a deployment version endpoint."""
    req = urllib.request.Request(version_url, headers={"Accept": "application/json", "User-Agent": "gategateforge/1.8"})
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object from {version_url}")
    return {
        "deployed_sha": str(data.get("git_sha") or data.get("sha") or data.get("commit_sha") or ""),
        "runtime_artifact_digest": str(data.get("artifact_digest") or data.get("image_digest") or ""),
        "raw": data,
    }
