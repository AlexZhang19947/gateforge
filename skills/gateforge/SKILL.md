---
name: gateforge
description: Route task coordination, passive handoffs, pluggable native agent checks, shadow diff evaluation, doctor checks, and legacy delivery runs to the `gateforge` CLI. Use when running plan/register/receive/assess/rework/revoke, agents list/check, doctor, shadow-eval, or legacy run management.
---

# GateForge CLI Router

`gateforge` is a zero-dependency Python >=3.10 coordination and delivery control plane (config in `~/.config/gateforge/`, state in `~/.local/state/gateforge/`). Never pollute target repositories with personal state or secrets.

## Workspace Boundary

- **Legacy repo (`paper-SOP` / `paper-SOP-website`)**: Continues using `autopilot` (`tri-force-autopilot`). Do not migrate or mix `gateforge` into legacy `paper-SOP` runs unless explicitly requested.
- **Other repos** (e.g., `hanshou-paper2`, `paper-anti-ai-rewrite`, `crossproof`, `signalpass-infra`, and future repos): Use **`gateforge`** via external profiles in `~/.config/gateforge/profiles/<project>.json` (zero repo footprint).

## GateForge 3.0 Core Verbs (Recommended)

### 1. Passive Local Coordination (M2 — no model CLI, no network, no auto-commit)
- `gateforge plan --contract <file> [--workspace <repo>]` — dry-run proposal & capability check
- `gateforge register --contract <file> --approve <digest> [--previous <rev>] [--carry-review <ref>] [--workspace <repo>]` — register an explicitly approved task revision
- `gateforge receive <task_id> --input <receipt.json> [--artifact <file>] [--workspace <repo>] [--attest <file>]` — receive report, patch, commit, or proof material (read-only Git observation; never runs `--apply` or project tests)
- `gateforge assess <task_id>` — compute evidence status, unresolved obligations, and next actor
- `gateforge rework <task_id> --approve <digest>` — authorize rework carrying unresolved review obligations
- `gateforge revoke <task_id> --approve <digest>` — revoke approval for an active task

Use a dedicated, clean private `--state-root` for local coordination v3 databases; do not mix with legacy v2 `state.db`.

### 2. Pluggable Native Agent Layer (M3 — stdlib-only core, no vendor enum)
- `gateforge agents list` — list registered agents and honest capability declarations
- `gateforge agents check --agent <name>` — check availability of any registered agent (`codex`, `opencode`, `agy`, or custom plugin/entry point)
  - `codex`: supports enforced `read_only=True` and `--ephemeral`.
  - `opencode`: supports `opencode` and `opencode-go` channels (`--model <provider/model>#<effort>`, `--title GateForge` for Go); `supports_read_only=False`. Authorized via explicit `permit_id` through `DispatchGuard` (no default strict Go block in the new `agents/` layer).
  - `agy`: direct Antigravity CLI (no Orca dependency); `--mode plan` is advisory, so `supports_read_only=False`.

### 3. Read-Only Pre-flight & Risk Checks
- `gateforge doctor --project <project>` — static environment, profile, and legacy delivery matrix check
- `gateforge shadow-eval --project <project> --repo <repo> [--base <ref>] [--head HEAD] [--write-report]` — read-only diff, secret scan, and high-risk path evaluation

## Legacy v2 Commands (Backward Compatibility Only)

Keep existing legacy commands (`init`, `run`, `drive`, `verify`, `open-pr`, `discuss`, `promote`, `resume`, `status`, `abort`, `supersede`, `invocation`, `usage`, `quota`) only for backward compatibility and historical `UNKNOWN`/sealed-record protection.

- `status --reconcile` is strictly read-only.
- F3 (issue claim sub-action verification & paginated linkback) and F4 (cleanup ownership & execution receipts) are fixed in M4a.
- Legacy strict-Go custody fences and historical `T5-A` `UNKNOWN` records remain protected in the legacy v2 layer.
- External Crossproof execution remains disabled pending verified isolation.

## Safety Boundaries

1. Never use legacy `drive`/`orchestrator` paths for new M5+ trials when the M2/M3 flow suffices.
2. Require explicit authorization (`permit_id` in `DispatchGuard`, `--approve` in local handoffs) before invoking models or advancing state.
3. Never bypass `production_gate: mandatory_human`, never push directly to production branches without approval, never commit secrets, and never run destructive cleanup without explicit authorization and execution readback.
