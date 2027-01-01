# GateForge Setup & Configuration Guide

GateForge keeps all configuration and state outside target repositories so you never pollute project checkouts or commit secrets.

- **Config root** (default `~/.config/gateforge/`, override with `--config-root`): `models.json` and `profiles/<project>.json`
- **State root** (default `~/.local/state/gateforge/`, override with `--state-root`): SQLite ledgers and local task records

> For passive local coordination, use a **separate, dedicated private `--state-root`** and do not mix it with legacy `state.db` files.

---

## 1. Install

```bash
pip install git+https://github.com/AlexZhang19947/gateforge.git@main
gateforge --version
```

Requires **Python ≥ 3.10**. Zero third-party runtime dependencies.

---

## 2. Check Available Native Agents

```bash
gateforge agents list
gateforge agents check --agent codex
gateforge agents check --agent opencode
gateforge agents check --agent agy
```

Built-in adapters:

- **`codex`**: Supports `implement`, `review`, and `plan`; enforces read-only sandboxing (`-s read-only`) on fresh `--ephemeral` `codex exec --json` runs. Read-only sandboxing is separate from M2 review sign-off identity: `codex-cli 0.180.0` omits `model` and `turn_id` on `turn.completed` (surfaced as an advisory in `gateforge agents check --agent codex`), `--ephemeral` sessions are not persisted for rework resume, and `codex exec resume` cannot enforce `-s read-only`. Treat runs missing verifiable native `actual_model` or `turn_id` as unsigned references only.
- **`opencode`**: Supports `implement` and `plan` across `opencode` and `opencode-go` channels (`--model <provider/model>#<effort>`, `--title GateForge` for Go). `supports_read_only=False`. Reads back `actual_model` / `actual_variant` via `session.message.list` when the event stream omits model fields (requires persistent OpenCode DB; refuses `OPENCODE_DB=':memory:'`).
- **`agy`**: Direct `agy --print --output-format json` adapter (no Orca dependency). `--mode plan` is advisory planning, so `supports_read_only=False`.
- **Custom agents**: Register via `AgentRegistry.register(...)` or the `gateforge.agents` entry point group without modifying core code or CLI enums.

Install [`skills/gateforge/SKILL.md`](../skills/gateforge/SKILL.md) into your host agent if you want automatic CLI routing.

---

## 3. Initialize External Project Configuration

```bash
gateforge init --project my-app
gateforge doctor --project my-app
```

`init` creates `~/.config/gateforge/profiles/my-app.json` and initializes `models.json` only if missing (it never overwrites an existing `models.json`). Pass `--original-route` only if you intentionally want the bundled template for a **new** configuration.

### `models.json` Overview

See [`profiles.example/models.example.json`](../profiles.example/models.example.json) for a full example. Each pool defines:

- `engine`: `cli` or `host`
- `provider` and `family`
- `command` (for `cli` pools, e.g. `["codex", "exec"]` or `["opencode", "run", "--standalone", "--format", "json"]`)
- `allowed_data_tiers` (e.g. `["public", "private"]`)

### `profiles/<project>.json` Overview

See [`profiles.example/open-source-lib.json`](../profiles.example/open-source-lib.json) and [`profiles.example/two-stage-fullstack.json`](../profiles.example/two-stage-fullstack.json). Key fields:

```json
{
  "schema_version": "profile.v1",
  "project_id": "my-app",
  "data_tier": "public",
  "repos": {
    "main": {
      "repo_id": "github:your-org/my-app",
      "local_path": "/path/to/my-app",
      "default_base_branch": "main"
    }
  },
  "release_topology": {
    "mode": "trunk_based",
    "production_branch": "main",
    "production_gate": "mandatory_human",
    "trunk_merge_triggers_production": false
  }
}
```

### Run Read-Only Pre-flight & Diff Audit

```bash
gateforge doctor --project my-app
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

Pass `--write-report` to `shadow-eval` to save the report under the external state root.

---

## 4. Passive Local Coordination

For task registration, artifact/patch/commit handoffs, sequential independent review, rework authorization, and revocation without starting any model CLI, see **[`LOCAL.md`](LOCAL.md)**.

Quick reminder of CLI syntax (`<task_id>` is a positional argument for `receive`, `assess`, `rework`, and `revoke`):

```bash
gateforge --state-root /path/to/private-state plan --contract task.json [--workspace /path/to/repo]
gateforge --state-root /path/to/private-state register --contract task.json --approve <CONTRACT_DIGEST> [--previous <OLD_DIGEST>] [--carry-review <REF>] [--workspace /path/to/repo]
gateforge --state-root /path/to/private-state receive <task_id> --input receipt.json [--artifact <file>] [--attest <REFERENCE>] [--workspace /path/to/repo]
gateforge --state-root /path/to/private-state assess <task_id>
gateforge --state-root /path/to/private-state rework <task_id> --approve <REVIEW_DIGEST>
gateforge --state-root /path/to/private-state revoke <task_id> --approve <CONTRACT_DIGEST>
gateforge --state-root /path/to/private-state status --task <task_id>
```

---

## 5. Legacy Inspection, Accounting & Controls

These commands operate strictly on existing legacy `state.db` ledgers:

```bash
gateforge status [--project <id>] [--reconcile]
gateforge invocation inspect <attempt> [--native-snapshot <path>]
gateforge invocation resolve <attempt> [--native-snapshot <path>] [--evidence <path>] [--decision <d>]
gateforge usage <run_id> [--rates <rates.v1.json>] [--billing <billing.v1.json>]
gateforge abort <run_id> [--reason <text>]
gateforge supersede <run_id> --by <other_run_id>
gateforge quota reset <pool>
gateforge quota hint <pool=pct>
```

- `status --reconcile` is strictly read-only (inspects PIDs, worktrees, and WAL without mutating DBs or checkouts).
- `invocation resolve --apply` is unavailable in this build.
- Optional `--rates` (`rates.v1`, up to 1 MiB) and `--billing` (`billing.v1`, mode `0600`, up to 1 MiB) files stay local.
- The retired orchestration commands (`run`, `resume`, `discuss`, `drive`, `promote`, `verify`, `open-pr`) are no longer part of the CLI; their historical code is archived at Git tag [`v2-legacy-archive`](https://github.com/AlexZhang19947/gateforge/tree/v2-legacy-archive).

---

## 6. Troubleshooting

- **Legacy `delivery_matrix` blockers in `gateforge doctor`**: `delivery_matrix` evaluates retired v2 orchestration slots and stays fail-closed. Codes such as `GO_BINDING_REQUIRED`, `GO_HOST_CUSTODY_UNAVAILABLE`, and `CROSSPROOF_ISOLATION_REQUIRED` do **not** mean the M3 `gateforge agents` (`opencode` / `opencode-go`) adapter or the standalone `scripts/crossproof_bridge.py` bridge are unavailable. Check active adapters with `gateforge agents check --agent opencode` and use passive handoffs per [`LOCAL.md`](LOCAL.md).
- **OpenCode model readback is empty or unknown**: Ensure OpenCode is using its persistent database (not `OPENCODE_DB=':memory:'`) and inspect `event_counts` / `error_kinds` when an upstream `retry` or `error` occurred. GateForge fails closed rather than copying `declared_model` into `actual_model`.
- **`codex` model / turn identity unavailable**: `codex-cli 0.180.0` `codex exec --json` omits `model` and `turn_id` on `turn.completed` under all CLI flags, and `--ephemeral` disables session persistence for rework resume (while `exec resume` lacks `-s read-only`). `gateforge agents check --agent codex` surfaces this as a `CODEX_TURN_MODEL_UNAVAILABLE` advisory; keep such reviews as explicit `unsigned_reference` results rather than fabricating `turn_id` or signing off from requested `-m` model, exit code `0`, or `"PASS"` text.
- **GitHub integration checks**: For `ops/issue_sync.py` callers, run `gh auth login` (or set `GITHUB_TOKEN` / `GH_TOKEN`). Every claim sub-action is verified individually, and partial failures stay `UNKNOWN`.
- **State root mismatch**: Keep local coordination ledgers in a dedicated private `--state-root`, separate from legacy `state.db` files.

See **[`DELIVERY.md`](DELIVERY.md)** for full security and authorization boundaries.
