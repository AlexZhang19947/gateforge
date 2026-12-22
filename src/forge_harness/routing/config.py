"""Two-layer configuration loader (optional in-repo public config + local ~/.config override)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when configuration files are invalid or missing required fields."""


def default_config_root() -> Path:
    return Path.home() / ".config" / "forge-harness"


def default_state_root() -> Path:
    return Path.home() / ".local" / "state" / "forge-harness"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def load_models_config(config_root: Path | None = None) -> dict[str, Any]:
    root = config_root or default_config_root()
    path = root / "models.json"
    if not path.exists():
        raise ConfigError(f"models.json not found at {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != "models.v1":
        raise ConfigError(f"Unsupported models.json schema_version: {data.get('schema_version')!r}")
    if not isinstance(data.get("pools"), dict) or not isinstance(data.get("slots"), dict):
        raise ConfigError("models.json requires 'pools' and 'slots' objects")
    return data


def load_project_profile(
    project_id: str,
    *,
    repo_root: Path | None = None,
    config_root: Path | None = None,
) -> dict[str, Any]:
    """Load optional in-repo .forge/project.json and overlay ~/.config/forge-harness/profiles/<project>.json."""
    base: dict[str, Any] = {}
    if repo_root is not None:
        in_repo = Path(repo_root) / ".forge" / "project.json"
        if in_repo.exists():
            base = json.loads(in_repo.read_text(encoding="utf-8"))

    root = config_root or default_config_root()
    local_path = root / "profiles" / f"{project_id}.json"
    override: dict[str, Any] = {}
    if local_path.exists():
        override = json.loads(local_path.read_text(encoding="utf-8"))

    if not base and not override:
        raise ConfigError(f"No profile found for project {project_id!r} (checked in-repo and {local_path})")

    merged = _deep_merge(base, override)
    if merged.get("schema_version") != "profile.v1":
        raise ConfigError(f"Unsupported profile schema_version: {merged.get('schema_version')!r}")
    if merged.get("project_id") != project_id:
        raise ConfigError(f"Profile project_id mismatch: expected {project_id!r}, got {merged.get('project_id')!r}")
    # Production gate is hard-locked and cannot be weakened by configuration.
    topo = merged.setdefault("release_topology", {})
    if topo.get("production_gate", "mandatory_human") != "mandatory_human":
        raise ConfigError("release_topology.production_gate must remain 'mandatory_human'")
    topo["production_gate"] = "mandatory_human"
    return merged


def init_project_files(
    *,
    project_id: str,
    config_root: Path | None = None,
    models_template: dict[str, Any],
    profile_template: dict[str, Any],
    overwrite_profile: bool = False,
) -> dict[str, str]:
    """Incrementally initialize project config without ever overwriting existing global models.json."""
    root = config_root or default_config_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / "profiles").mkdir(parents=True, exist_ok=True)

    actions: dict[str, str] = {}
    models_path = root / "models.json"
    if models_path.exists():
        actions["models.json"] = "preserved_existing"
    else:
        models_path.write_text(json.dumps(models_template, indent=2) + "\n", encoding="utf-8")
        actions["models.json"] = "created"

    prof = copy.deepcopy(profile_template)
    prof["project_id"] = project_id
    prof_path = root / "profiles" / f"{project_id}.json"
    if prof_path.exists() and not overwrite_profile:
        actions[f"profiles/{project_id}.json"] = "preserved_existing"
    else:
        prof_path.write_text(json.dumps(prof, indent=2) + "\n", encoding="utf-8")
        actions[f"profiles/{project_id}.json"] = "written"
    return actions
