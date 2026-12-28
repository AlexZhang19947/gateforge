"""Two-layer configuration loader (optional in-repo public config + local ~/.config override)."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any, Callable


class ConfigError(ValueError):
    """Raised when configuration files are invalid or missing required fields."""


VALID_CROSSPROOF_VERIFIERS = frozenset({"none", "auto", "crossproof"})
VALID_CROSSPROOF_TIERS = frozenset({"S", "M", "L"})
VALID_CROSSPROOF_RISKS = frozenset({"normal", "high"})
DEFAULT_CROSSPROOF_TIERS: tuple[str, ...] = ("M", "L")
DEFAULT_CROSSPROOF_RISKS: tuple[str, ...] = ("high",)
DEFAULT_CROSSPROOF_BIN = "crossproof"


def validate_crossproof_policy(raw: Any) -> dict[str, Any]:
    """Validate and normalize an optional profile `crossproof` configuration block."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("profile.crossproof must be an object when present")

    required = raw.get("required", True)
    if type(required) is not bool:
        raise ConfigError("profile.crossproof.required must be boolean")
    raw_tiers = raw.get("enabled_tiers", list(DEFAULT_CROSSPROOF_TIERS))
    if not isinstance(raw_tiers, list) or not all(isinstance(t, str) for t in raw_tiers):
        raise ConfigError("profile.crossproof.enabled_tiers must be a list of strings (S, M, L)")
    enabled_tiers: list[str] = []
    for item in raw_tiers:
        norm = item.strip().upper()
        if norm not in VALID_CROSSPROOF_TIERS:
            raise ConfigError(
                f"Invalid tier {item!r} in profile.crossproof.enabled_tiers; allowed: {sorted(VALID_CROSSPROOF_TIERS)}"
            )
        if norm not in enabled_tiers:
            enabled_tiers.append(norm)

    raw_risks = raw.get("enabled_risks", list(DEFAULT_CROSSPROOF_RISKS))
    if not isinstance(raw_risks, list) or not all(isinstance(r, str) for r in raw_risks):
        raise ConfigError("profile.crossproof.enabled_risks must be a list of strings (normal, high)")
    enabled_risks: list[str] = []
    for item in raw_risks:
        norm = item.strip().lower()
        if norm not in VALID_CROSSPROOF_RISKS:
            raise ConfigError(
                f"Invalid risk {item!r} in profile.crossproof.enabled_risks; allowed: {sorted(VALID_CROSSPROOF_RISKS)}"
            )
        if norm not in enabled_risks:
            enabled_risks.append(norm)

    discuss_verifier = str(raw.get("discuss_verifier", "none")).strip().lower()
    if discuss_verifier not in VALID_CROSSPROOF_VERIFIERS:
        raise ConfigError(
            f"Invalid profile.crossproof.discuss_verifier {discuss_verifier!r}; allowed: {sorted(VALID_CROSSPROOF_VERIFIERS)}"
        )

    verify_verifier = str(raw.get("verify_verifier", "none")).strip().lower()
    if verify_verifier not in VALID_CROSSPROOF_VERIFIERS:
        raise ConfigError(
            f"Invalid profile.crossproof.verify_verifier {verify_verifier!r}; allowed: {sorted(VALID_CROSSPROOF_VERIFIERS)}"
        )

    raw_bin = raw.get("bin", DEFAULT_CROSSPROOF_BIN)
    if not isinstance(raw_bin, str) or not raw_bin.strip():
        raise ConfigError("profile.crossproof.bin must be a non-empty string")
    cp_bin = raw_bin.strip()

    raw_auto_trace = raw.get("auto_trace_dir", True)
    if not isinstance(raw_auto_trace, bool):
        raise ConfigError("profile.crossproof.auto_trace_dir must be a boolean")

    return {
        "required": required,
        "enabled_tiers": enabled_tiers,
        "enabled_risks": enabled_risks,
        "discuss_verifier": discuss_verifier,
        "verify_verifier": verify_verifier,
        "bin": cp_bin,
        "auto_trace_dir": raw_auto_trace,
    }


def resolve_crossproof_policy(
    *,
    profile: dict[str, Any] | None,
    stage: str,
    tier: str | None = None,
    risk: str | None = None,
    heavy: bool = False,
    original_tier: str | None = None,
    original_risk: str | None = None,
    cli_verifier: str | None = None,
    cli_bin: str | None = None,
) -> dict[str, Any]:
    """Resolve effective Crossproof verifier mode, executable, and auto_trace_dir.

    Precedence:
      1. A matching mandatory external verifier cannot be disabled by the CLI.
      2. When CLI `--verifier` is omitted (`None`), if the profile defines a `crossproof` block
         and either `tier` matches `enabled_tiers` or `risk` matches `enabled_risks`, use
         `discuss_verifier` (for `stage="discuss"`) or `verify_verifier` (for `stage="verify"`).
      3. Otherwise default to `"none"` (100% backward-compatible with profiles lacking `crossproof`).
    """
    norm_stage = str(stage or "").strip().lower()
    if norm_stage not in {"discuss", "verify"}:
        raise ValueError(f"Unsupported crossproof policy stage {stage!r}; expected 'discuss' or 'verify'")

    raw_cp = (profile or {}).get("crossproof") if isinstance(profile, dict) else None
    cp_cfg = validate_crossproof_policy(raw_cp) if isinstance(raw_cp, dict) and raw_cp else None

    if cli_bin is not None and str(cli_bin).strip():
        resolved_bin = str(cli_bin).strip()
    elif cp_cfg is not None:
        resolved_bin = str(cp_cfg["bin"])
    else:
        resolved_bin = DEFAULT_CROSSPROOF_BIN

    auto_trace_dir = bool(cp_cfg["auto_trace_dir"]) if cp_cfg is not None else True

    # Escalation adds obligations. It never discards the original risk.
    levels = {str(value).strip().upper() for value in (tier, original_tier) if value}
    risks = {str(value).strip().lower() for value in (risk, original_risk) if value}
    if heavy or "L" in levels:
        risks.add("high")
    matched = bool(cp_cfg and (levels.intersection(cp_cfg["enabled_tiers"])
                               or risks.intersection(cp_cfg["enabled_risks"])))
    if matched and cp_cfg["required"] and cp_cfg[norm_stage + "_verifier"] == "crossproof":
        if cli_verifier is not None and str(cli_verifier).strip().lower() != "crossproof":
            raise ConfigError("CROSSPROOF_REQUIRED: verifier downgrade denied")
        if cli_bin is not None and str(cli_bin).strip() != cp_cfg["bin"]:
            raise ConfigError("CROSSPROOF_REQUIRED: verifier binary changed")
    if cli_verifier is not None:
        norm_cli = str(cli_verifier).strip().lower()
        if norm_cli not in VALID_CROSSPROOF_VERIFIERS:
            raise ValueError(
                f"Unsupported verifier mode {cli_verifier!r}; allowed: {sorted(VALID_CROSSPROOF_VERIFIERS)}"
            )
        return {
            "verifier": norm_cli,
            "source": "cli",
            "bin": resolved_bin,
            "auto_trace_dir": auto_trace_dir,
            "matched": None,
        }

    if cp_cfg is None:
        return {
            "verifier": "none",
            "source": "default",
            "bin": resolved_bin,
            "auto_trace_dir": auto_trace_dir,
            "matched": False,
        }

    if matched:
        stage_verifier = cp_cfg["discuss_verifier"] if norm_stage == "discuss" else cp_cfg["verify_verifier"]
        return {
            "verifier": stage_verifier,
            "source": "profile",
            "bin": resolved_bin,
            "auto_trace_dir": auto_trace_dir,
            "matched": True,
        }

    return {
        "verifier": "none",
        "source": "profile_unmatched",
        "bin": resolved_bin,
        "auto_trace_dir": auto_trace_dir,
        "matched": False,
    }


def default_config_root() -> Path:
    return Path.home() / ".config" / "gateforge"


def default_state_root() -> Path:
    return Path.home() / ".local" / "state" / "gateforge"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def read_config(path):
    from gateforge.core.metering import unique_fields
    try:
        value = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError, OSError):
        raise ConfigError("Unreadable, malformed or ambiguous configuration") from None
    if not isinstance(value, dict):
        raise ConfigError("Configuration must be an object")
    return value


def load_models_config(config_root: Path | None = None) -> dict[str, Any]:
    root = config_root or default_config_root()
    path = root / "models.json"
    if not path.exists():
        raise ConfigError(f"models.json not found at {path}")
    data = read_config(path)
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
    """Load optional in-repo .gateforge/project.json and overlay ~/.config/gategateforge/profiles/<project>.json."""
    base: dict[str, Any] = {}
    if repo_root is not None:
        in_repo = Path(repo_root) / ".forge" / "project.json"
        if in_repo.exists():
            base = read_config(in_repo)

    root = config_root or default_config_root()
    local_path = root / "profiles" / f"{project_id}.json"
    override: dict[str, Any] = {}
    if local_path.exists():
        override = read_config(local_path)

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
    if "crossproof" in merged and merged["crossproof"] is not None:
        merged["crossproof"] = validate_crossproof_policy(merged["crossproof"])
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


def detect_local_models_config(
    *,
    fallback_template: dict[str, Any],
    which_fn: Callable[[str], str | None] = shutil.which,
) -> tuple[dict[str, Any], list[str]]:
    """Auto-detect installed agent CLIs/hosts and synthesize a ready-to-run models.v1 config."""
    candidates: list[tuple[str, tuple[str, ...], str, dict[str, Any], str, str]] = [
        (
            "codex",
            ("codex",),
            "codex",
            {"engine": "cli", "provider": "openai", "family": "openai", "command": ["codex", "exec"], "allowed_data_tiers": ["public", "private"]},
            "gpt-6.3-astra",
            "high",
        ),
        (
            "opencode",
            ("opencode",),
            "opencode",
            {"engine": "cli", "provider": "opencode", "family": "deepseek", "command": ["opencode", "run", "--standalone", "--format", "json"], "allowed_data_tiers": ["public", "private"]},
            "opencode-go/deepseek-v4.1-flash",
            "high",
        ),
        (
            "orca",
            ("orca",),
            "orca_host",
            {"engine": "host", "provider": "host_runtime", "family": "google", "command": ["orca", "agent", "launch", "--agent", "antigravity"], "allowed_data_tiers": ["public", "private"]},
            "gemini-4-neon",
            "medium",
        ),
        (
            "antigravity",
            ("agy", "antigravity"),
            "antigravity",
            {"engine": "cli", "provider": "google", "family": "google", "command": ["agy"], "allowed_data_tiers": ["public", "private"]},
            "gemini-4-neon",
            "medium",
        ),
        (
            "claude",
            ("claude",),
            "claude_cli",
            {"engine": "cli", "provider": "anthropic", "family": "anthropic", "command": ["claude", "-p"], "allowed_data_tiers": ["public", "private"]},
            "claude-sonnet-5-5",
            "medium",
        ),
        (
            "dsh",
            ("dsh",),
            "dsh_cli",
            {"engine": "cli", "provider": "deepseek", "family": "deepseek", "command": ["dsh", "--profile", "headless", "--json"], "allowed_data_tiers": ["public", "private"]},
            "deepseek-v4-flash",
            "high",
        ),
        (
            "pi",
            ("pi",),
            "pi_cli",
            {"engine": "cli", "provider": "pi", "family": "pi", "command": ["pi"], "allowed_data_tiers": ["public", "private"]},
            "default",
            "medium",
        ),
    ]

    detected_tools: list[str] = []
    pools: dict[str, dict[str, Any]] = {}
    defaults: dict[str, tuple[str, str]] = {}
    for tool_name, bin_names, pool_name, pool_cfg, default_model, default_effort in candidates:
        matched_bin = next((b for b in bin_names if which_fn(b)), None)
        if matched_bin:
            detected_tools.append(tool_name)
            cfg_copy = copy.deepcopy(pool_cfg)
            if cfg_copy.get("command") and tool_name == "antigravity":
                cfg_copy["command"] = [matched_bin]
            pools[pool_name] = cfg_copy
            defaults[pool_name] = (default_model, default_effort)

    if not pools:
        return copy.deepcopy(fallback_template), []

    first_pool = next(iter(pools.keys()))
    # Only a new recommendation. init_project_files preserves an existing selection.
    coder_pool = next((name for name in ("codex", "orca_host") if name in pools), first_pool)
    if {"orca_host", "opencode", "codex"} <= pools.keys():
        # Preserve the cross-family template. A missing subscription binding
        # is surfaced by readiness checks, never a reason to substitute Codex.
        coder_pool = "opencode"
    auditor_pool = next((name for name in ("codex", "orca_host", "claude_cli") if name in pools), coder_pool)
    coord_pool = "orca_host" if "orca_host" in pools else ("antigravity" if "antigravity" in pools else auditor_pool)

    slots = {
        "slot:coordinator": {"pool": coord_pool, "model": defaults[coord_pool][0], "effort": defaults[coord_pool][1]},
        "slot:coder": {"pool": coder_pool, "model": defaults[coder_pool][0], "effort": defaults[coder_pool][1]},
        "slot:auditor": {"pool": auditor_pool, "model": defaults[auditor_pool][0], "effort": defaults[auditor_pool][1]},
    }
    return {"schema_version": "models.v1", "pools": pools, "slots": slots}, detected_tools


KNOWN_DETECTABLE_TOOLS: tuple[str, ...] = ("codex", "opencode", "orca", "antigravity", "claude", "dsh", "pi")

_SLOT_ROLE_REASONS: dict[str, str] = {
    "slot:coordinator": "Orchestrates planning, task decomposition, and routing; moderate effort balances speed and quota.",
    "slot:coder": "Implements changes inside an isolated worktree backed by PreHandoffHook local checks; prioritizes high-quota coding models.",
    "slot:auditor": "Runs independent, prose-stripped evidence-only VERIFY; prefers a separate model family and higher effort to prevent self-review blind spots.",
    "slot:challenger": "Generates adversarial counterexamples executed inside a hardened no-network container sandbox.",
}


def explain_model_assignments(
    *,
    models_cfg: dict[str, Any],
    detected_tools: list[str],
    config_root: Path,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Build a transparent, user-facing explanation of detected tools, role assignments, diversity tier, and local footprint."""
    pools = models_cfg.get("pools") or {}
    slots = models_cfg.get("slots") or {}

    slot_rationale: dict[str, dict[str, Any]] = {}
    for slot_name, slot_cfg in slots.items():
        if not isinstance(slot_cfg, dict):
            continue
        pool_name = str(slot_cfg.get("pool") or "")
        pool_info = pools.get(pool_name) if isinstance(pools.get(pool_name), dict) else {}
        channel = str(slot_cfg.get("model","")).split("/", 1)[0]
        blocked = (channel in ("opencode-go","opencode")
                   or any(cfg.get(key) in ("opencode","opencode-go","deepseek","opencode_cli")
                          for cfg in (slot_cfg,pool_info) for key in ("provider","adapter","engine","provider_id")))
        slot_rationale[slot_name] = {
            "availability": "BLOCKED" if blocked else "NOT_CHECKED",
            "restriction": ("GO_HOST_CUSTODY_UNAVAILABLE" if channel == "opencode-go"
                            else "OPENCODE_ISOLATION_REQUIRED") if blocked else None,
            "pool": pool_name,
            "provider": pool_info.get("provider", "unknown"),
            "family": pool_info.get("family", "unknown"),
            "model": slot_cfg.get("model", "default"),
            "effort": slot_cfg.get("effort", "medium"),
            "reason": _SLOT_ROLE_REASONS.get(
                slot_name,
                "Custom slot configured in models.json.",
            ),
        }

    coder_family = slot_rationale.get("slot:coder", {}).get("family")
    auditor_family = slot_rationale.get("slot:auditor", {}).get("family")
    if coder_family and auditor_family and coder_family != "unknown" and auditor_family != "unknown" and coder_family != auditor_family:
        diversity_tier = "cross_family"
        diversity_note = (
            f"True cross-family adversary: coder ({coder_family}) and auditor ({auditor_family}) "
            "come from different model families."
        )
    else:
        diversity_tier = "same_family"
        diversity_note = (
            "Single-family setup: verification relies on fresh isolated sessions and prose-stripped "
            "evidence-only VERIFY. Add a second model family in models.json to unlock cross-family blind review."
        )

    if any(slot["availability"] == "BLOCKED" for slot in slot_rationale.values()):
        diversity_note = "Configured families only. OpenCode execution is blocked. Review the roles before starting."
    undetected = [tool for tool in KNOWN_DETECTABLE_TOOLS if tool not in set(detected_tools)]
    resolved_state = str(state_root) if state_root is not None else "~/.local/state/gateforge"
    return {
        "detected_tools": list(detected_tools),
        "undetected_tools": undetected,
        "diversity_tier": diversity_tier,
        "diversity_note": diversity_note,
        "slot_rationale": slot_rationale,
        "footprint": {
            "config_dir": str(config_root),
            "state_dir": resolved_state,
            "repo_files_added": 0,
            "telemetry": "none (zero external telemetry; only providers in allowed_providers receive repo context)",
        },
        "how_to_customize": f"Edit {config_root / 'models.json'} to swap pools, models, or effort levels anytime without touching your repository.",
    }
