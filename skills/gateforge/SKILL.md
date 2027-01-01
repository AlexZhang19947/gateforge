---
name: gateforge
description: Route task coordination, passive handoffs, pluggable native agent checks, shadow diff evaluation, doctor checks, and legacy ledger inspection to the `gateforge` CLI. Use when running plan/register/receive/assess/rework/revoke, agents list/check, doctor, shadow-eval, or legacy ledger commands.
---

# GateForge CLI Router

`gateforge` is a zero-dependency Python >=3.10 coordination and verification control plane (config in `~/.config/gateforge/`, state in `~/.local/state/gateforge/`). Never pollute target repositories with personal state or secrets.

## Core Commands

### 1. Passive Local Coordination (no model CLI, no network, no auto-commit)
- `gateforge plan --contract <file> [--workspace <repo>]` — dry-run proposal & capability check
- `gateforge register --contract <file> --approve <digest> [--previous <rev>] [--carry-review <ref>] [--workspace <repo>]` — register an explicitly approved task revision
- `gateforge receive <task_id> --input <receipt.json> [--artifact <file>] [--workspace <repo>] [--attest <reference>]` — receive report, patch, commit, or proof material (read-only Git observation; never runs `--apply` or project tests)
- `gateforge assess <task_id>` — compute evidence status, unresolved obligations, and next actor
- `gateforge rework <task_id> --approve <digest>` — authorize rework carrying unresolved review obligations
- `gateforge revoke <task_id> --approve <digest>` — revoke approval for an active task
- `gateforge status --task <task_id>` — show the stored projection for a registered local task

Use a dedicated, clean private `--state-root` for local coordination databases; do not mix with legacy `state.db`. For optional zero-invasion loose coupling with Crossproof `.trace/` artifacts, see [`skills/gateforge-crossproof/SKILL.md`](../gateforge-crossproof/SKILL.md) and [`scripts/crossproof_bridge.py`](../../scripts/crossproof_bridge.py).

#### Minimal `plan --contract` JSON Schema

Matches `validate_task` in [`src/gateforge/contracts/local.py`](../../src/gateforge/contracts/local.py); full workflow and receipt formats are in [`docs/LOCAL.md`](../../docs/LOCAL.md). **Unexpected keys at any level are rejected with `"Invalid or unexpected fields"`.**

- Top-level **required**: `task`, `revision` (int `>= 1`), `project`, `goal`, `kind` (`"report" | "patch" | "commit"`), `endpoint` (same as `kind` or `"review"`), `author`, `criteria`
- Top-level **optional**: `scope` (required for `commit`/`patch`, forbidden for `report`), `policy` (64-char SHA-256 hex), `bugfix` (bool; if `true`, requires a `"repro"` criterion)
- `criteria[*]` **required**: `id`, `standard`, `source` (`"artifact" | "scope" | "manual" | "check" | "repro" | "review"`); **optional**: `by` (required and `!= author` for non-`artifact`/non-`scope` sources; forbidden for `artifact`/`scope`), `waiver_by` (`source == "repro"` only, `!= author`)
- `scope` **required** (for `commit`/`patch`; all 7 keys required, no optional keys): `repo`, `base` (40/64-char non-zero commit SHA), `branch`, `allow` (non-empty path list), `deny`, `expected`, `required`

Minimal `report` contract:
```json
{"task":"notes","revision":1,"project":"sample","goal":"Document compatibility","kind":"report","endpoint":"report","author":"writer","criteria":[{"id":"A","standard":"Covers versions and scope","source":"artifact"}]}
```

Minimal `commit` (or `patch`) contract:
```json
{"task":"change","revision":1,"project":"sample","goal":"Update main module","kind":"commit","endpoint":"commit","author":"writer","criteria":[{"id":"S","standard":"Scoped change","source":"scope"}],"scope":{"repo":"lib","base":"1111111111111111111111111111111111111111","branch":"work","allow":["src/"],"deny":[],"expected":["src/"],"required":["src/main.py"]}}
```

### 2. Pluggable Native Agent Layer (stdlib-only core, no vendor enum)
- `gateforge agents list` — list registered agents and honest capability declarations
- `gateforge agents check --agent <name>` — check availability of any registered agent (`codex`, `opencode`, `agy`, or custom plugin/entry point)
  - `codex`: enforces read-only sandboxing (`-s read-only`) on fresh `--ephemeral` `codex exec --json` runs, but read-only sandboxing is separate from M2 review sign-off identity. `codex-cli 0.180.0` omits `model` and `turn_id` on `turn.completed`, `--ephemeral` sessions are not persisted for rework resume, and `codex exec resume` cannot enforce `-s read-only`; treat runs missing native `actual_model` or `turn_id` as **unsigned reference only** (never attest using requested `-m` model, exit code `0`, or `"PASS"` text).
  - `opencode`: supports `opencode` and `opencode-go` channels (`--model <provider/model>#<effort>`, `--title GateForge` for Go); `supports_read_only=False`. Authorized via explicit `permit_id` through `DispatchGuard`. Reads back `actual_model` / `actual_variant` via `session.message.list` when the event stream omits model fields.
  - `agy`: direct CLI adapter (no Orca dependency); `--mode plan` is advisory, so `supports_read_only=False`.

### 3. Configuration, Pre-flight & Risk Checks
- `gateforge init --project <project> [--original-route]` — initialize external project config without overwriting `models.json`
- `gateforge doctor [--project <project>]` — static environment and configuration check
- `gateforge shadow-eval --project <project> --repo <repo> [--base <ref>] [--head HEAD] [--track fast|standard|heavy] [--write-report]` — read-only diff, secret scan, and high-risk path evaluation

### 4. Legacy Ledger Inspection & Controls
- `gateforge status [--project <project>] [--reconcile]` — inspect legacy `state.db` runs (`--reconcile` is strictly read-only)
- `gateforge invocation inspect|resolve <attempt> [--native-snapshot <path>]` — offline read-only inspection/preview (`--apply` unavailable)
- `gateforge usage <run_id> [--rates <file>] [--billing <file>]` — redacted accounting for a legacy run
- `gateforge abort <run_id> [--reason <text>]` / `supersede <run_id> --by <id>` / `quota reset|hint` — legacy run state controls and pool cooldown hints

The former orchestration commands (`run`, `resume`, `discuss`, `drive`, `promote`, `verify`, `open-pr`) have been retired and removed from the CLI (archived at tag `v2-legacy-archive`).

## Safety Boundaries

1. Prefer passive local handoffs and pluggable `gateforge.agents` adapters for new work.
2. Require explicit authorization (`permit_id` in `DispatchGuard`, `--approve` in local handoffs) before invoking models or advancing state.
3. Never treat requested model flags, exit code `0`, or assistant prose (`"PASS"`) as review sign-off; M2 review attestation requires verifiable native `actual_model`, `session_id`, and `turn_id` bound to the exact candidate and review round.
4. Never bypass `production_gate: mandatory_human`, never push directly to production branches without approval, never commit secrets, and never run destructive cleanup without explicit authorization and execution readback.
