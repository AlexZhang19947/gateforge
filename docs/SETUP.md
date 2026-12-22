# GateForge Setup & Configuration Guide

A 1-page guide to binding your own AI subscriptions and repositories (macOS, Linux, and Windows).

---

## 1. Automatic Initialization (Recommended)

Run `gateforge init --project my-app`. GateForge scans your `PATH` for installed agents (`codex`, `opencode`, `orca`, `claude`, `dsh`, `pi`), pre-fills `~/.config/gateforge/models.json` (never overwriting an existing one), creates `~/.config/gateforge/profiles/my-app.json`, and prints your **assigned slots** and **next steps**.

> **Windows note**: `~/.config/gateforge/` resolves to `%USERPROFILE%\.config\gateforge\`. `chmod 600` is only needed on macOS/Linux.

---

## 2. Copy-Paste `models.json` Recipes (Pick Your Subscription)

Edit `~/.config/gateforge/models.json` anytime to swap models globally without touching any repository.

### Recipe A: Codex Only (Single Subscription)
```json
{
  "schema_version": "models.v1",
  "pools": {
    "codex": { "engine": "cli", "provider": "openai", "family": "openai", "command": ["codex", "exec"], "allowed_data_tiers": ["public", "private"] }
  },
  "slots": {
    "slot:coordinator": { "pool": "codex", "model": "gpt-6.3-astra", "effort": "medium" },
    "slot:coder":       { "pool": "codex", "model": "gpt-6.3-astra", "effort": "medium" },
    "slot:auditor":     { "pool": "codex", "model": "gpt-6.3-astra", "effort": "high" }
  }
}
```

### Recipe B: Claude Code Only
```json
{
  "schema_version": "models.v1",
  "pools": {
    "claude_cli": { "engine": "cli", "provider": "anthropic", "family": "anthropic", "command": ["claude", "-p"], "allowed_data_tiers": ["public", "private"] }
  },
  "slots": {
    "slot:coordinator": { "pool": "claude_cli", "model": "claude-sonnet-5-5", "effort": "medium" },
    "slot:coder":       { "pool": "claude_cli", "model": "claude-sonnet-5-5", "effort": "medium" },
    "slot:auditor":     { "pool": "claude_cli", "model": "claude-opus-5-5",   "effort": "high" }
  }
}
```

### Recipe C: Dual-Engine (OpenCode Coder + Codex Auditor)
```json
{
  "schema_version": "models.v1",
  "pools": {
    "opencode": { "engine": "cli", "provider": "opencode", "family": "deepseek", "command": ["opencode", "run", "--auto", "--format", "json"], "allowed_data_tiers": ["public", "private"] },
    "codex":    { "engine": "cli", "provider": "openai",   "family": "openai",   "command": ["codex", "exec"], "allowed_data_tiers": ["public", "private"] }
  },
  "slots": {
    "slot:coordinator": { "pool": "codex",    "model": "gpt-6.3-astra",                  "effort": "medium" },
    "slot:coder":       { "pool": "opencode", "model": "opencode-go/deepseek-v4.1-flash", "effort": "high" },
    "slot:auditor":     { "pool": "codex",    "model": "gpt-6.3-astra",                  "effort": "high" }
  }
}
```

### Recipe D: Full Multi-Subscription (Orca + Antigravity + OpenCode + Codex)
See [`profiles.example/models.example.json`](../profiles.example/models.example.json) — routes `slot:coordinator` to Orca/Antigravity (Gemini/Claude), `slot:coder` to OpenCode, and `slot:auditor` to Codex.

---

## 3. Minimum 4 Fields in `profiles/<project>.json`

1. **`repos.<key>.local_path` & `default_base_branch`**: Absolute path to your local repo and target branch (`main` or `develop`).
2. **`release_topology.mode`**: `"trunk_based"` (single `main`) or `"two_stage_promotion"` (`develop -> main`, where `production_gate` is always hard-locked to `"mandatory_human"`).
3. **`verification.l1_commands`**: Fast local test/lint command run by `PreHandoffHook` before handoff.
4. **`allowed_providers`**: Whitelist of providers from `models.json` allowed to touch this repo's code.

---

## 4. Quick Troubleshooting (macOS / Linux / Windows)

- **Python < 3.10**: Ensure `python3 --version` (or `py -3 --version` on Windows) is `>= 3.10`.
- **GitHub auth**: Run `gh auth login` (or export `GITHUB_TOKEN` / `GH_TOKEN`) before `gateforge open-pr --execute`.
- **Verify anytime**: Run `gateforge doctor --project my-app` → `gateforge run --project my-app --goal "test" --dry-run`.
