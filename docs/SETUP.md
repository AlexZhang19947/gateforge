# GateForge Setup & Configuration Guide

Configure GateForge for your own AI subscriptions and repositories in under 2 minutes (macOS, Linux, and Windows).

---

## 1. Fastest Way: Copy-Paste Prompt for Your Agent

Replace the 3 `<placeholders>` below and send this prompt to **Antigravity, Orca, Codex, OpenCode, Claude Code, DSH, or Pi**:

```text
Please install and configure GateForge for my project without adding any personal files to my repository:
1. Install GateForge from https://github.com/AlexZhang19947/gateforge (Python >= 3.10, zero runtime deps).
2. Run `gateforge init --project <my-project>` to auto-detect my installed CLIs/hosts.
3. Update `~/.config/gateforge/models.json` to match my subscriptions:
   - My subscriptions / agents: <e.g., Codex + OpenCode / Claude Code only / Orca + Antigravity>
   - Preferred coder model: <e.g., opencode-go/deepseek-v4.1-flash or gpt-6.3-astra>
   - Preferred independent auditor model: <e.g., gpt-6.3-astra or claude-opus-5-5>
4. Update `~/.config/gateforge/profiles/<my-project>.json`:
   - Local repo path: <e.g., /path/to/my-repo or C:\Users\me\code\my-repo>
   - Branch topology: <trunk_based (main) or two_stage_promotion (develop -> main)>
   - Local L1 check command: <e.g., pytest -q or npm test>
5. Run `gateforge doctor --project <my-project>` and `gateforge run --project <my-project> --goal "Smoke check" --dry-run`, then report the detected slots and plan to me.
```

> **Cross-platform note**: `~/.config/gateforge/` resolves to `%USERPROFILE%\.config\gateforge\` on Windows. `chmod 600` is only needed on macOS/Linux.

---

## 2. Copy-Paste `models.json` Recipes (Manual Reference)

Edit `~/.config/gateforge/models.json` anytime to swap models globally without touching any business repo.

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

1. **`repos.<key>.local_path` & `default_base_branch`**: Local repo path and target branch (`main` or `develop`).
2. **`release_topology.mode`**: `"trunk_based"` or `"two_stage_promotion"` (`production_gate` is always hard-locked to `"mandatory_human"`).
3. **`verification.l1_commands`**: Fast local test/lint command executed by `PreHandoffHook`.
4. **`allowed_providers`**: Provider whitelist from `models.json` permitted to inspect this repo.

## 4. Quick Troubleshooting (macOS / Linux / Windows)

- **Python < 3.10**: Verify `python3 --version` (or `py -3 --version` on Windows) is `>= 3.10`.
- **GitHub auth**: Run `gh auth login` (or set `GITHUB_TOKEN` / `GH_TOKEN`) before `gateforge open-pr --execute`.
- **Re-check anytime**: Run `gateforge doctor --project my-app` → `gateforge run --project my-app --goal "test" --dry-run`.
