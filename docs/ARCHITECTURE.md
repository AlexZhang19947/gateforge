# GateForge Architecture

GateForge keeps its **vendor-neutral coordination core** separate from **pluggable native agent CLIs** and **optional integrations / historical compatibility safeguards**.

## Layers

1. **Passive local coordination core**
   - `gateforge.contracts.local`, `gateforge.core.decision`, `gateforge.storage.local`, `gateforge.observers.git`, `gateforge.local`
   - Zero model CLIs, zero logins, zero network access required.
   - Manages task revisions, immutable delivery receipts, read-only Git/patch verification, sequential independent review, rework obligations, and human acceptance.
   - Optional standalone bridge outside `src/gateforge/`: `scripts/crossproof_bridge.py` deterministically converts Crossproof `.trace/` runs into fail-closed M2 `receive` envelopes and proof bundles without coupling core modules (see [`skills/gateforge-crossproof/SKILL.md`](../skills/gateforge-crossproof/SKILL.md)).
   - See [LOCAL.md](LOCAL.md).

2. **Pluggable native agent layer**
   - `gateforge.agents.protocol`, `gateforge.agents.registry`, `gateforge.agents.dispatch` — stdlib-only, zero vendor or legacy imports.
   - Built-in independent CLI adapters:
     - `gateforge.agents.codex` — `codex exec --ephemeral --json` (enforced `-s read-only` on fresh runs; refuses `resume` with `read_only=True` since `exec resume` lacks `-s`; surfaces `codex-cli 0.180.0` `CODEX_TURN_MODEL_UNAVAILABLE` advisory and marks reviews missing native `actual_model` / `turn_id` as `unsigned_reference`)
     - `gateforge.agents.opencode` — `opencode run --standalone --format json` (supports `opencode` and `opencode-go` channels with explicit `permit_id`, plus `session.message.list` readback; `supports_read_only=False`)
     - `gateforge.agents.agy` — direct `agy --print --output-format json` (no Orca dependency; `--mode plan` is advisory, `supports_read_only=False`)
   - Adding a custom agent requires only an adapter, capability declaration, and registry/entry-point registration — **zero edits** to core decision logic, SQLite schema, other adapters, or CLI enums (`gateforge agents list`, `gateforge agents check --agent <name>`).

3. **External safety guards**
   - Safe checkpoint reads and mixed legacy history holds.
   - Atomic human ownership handback without premature epoch advance.
   - Per-sub-action GitHub issue claim verification, WAL `UNKNOWN` on partial/unconfirmed writes, and paginated linkback lookup (`ops/issue_sync.py`, `adapters/integrations/github.py`).
   - Cleanup preconditions requiring explicit ownership matching, refusing conflicting IDs / `auto_remove`, and never reporting `cleaned` without an executor receipt or readback (`ops/closeout.py`).

## Retired Modules

The former orchestration stack is archived at Git tag [`v2-legacy-archive`](https://github.com/AlexZhang19947/gateforge/tree/v2-legacy-archive).

Removed from `src/gateforge/`:

- Orchestration entrypoints: `ops/drive.py`, `ops/orchestrator.py`, `ops/discuss.py`, `ops/verify_and_pr.py`, and CLI subcommands `run`, `resume`, `discuss`, `drive`, `promote`, `verify`, `open-pr`
- Legacy adapters: `adapters/crossproof.py`, `adapters/go_runtime.py` (inline fail-closed custody guard retained in `core/model_invocation.py`), `adapters/orca_host.py`, `adapters/opencode_cli.py` (replaced by `gateforge.agents.opencode`), `adapters/guard.py`, `adapters/integrations/staging.py`
- Synthetic rehearsal labs moved to `tests/labs/`: `go_authority.py`, `probe_plan.py`, `resolution_schema.py`, `probe_lab.py`, `resolution_lab.py`
- Runtime probing removed from `ops/doctor.py` (static `run_doctor` retained)

## Retained Safety & Compatibility Modules

- `ops/closeout.py`, `ops/merge_gate.py`, `ops/execution.py` — cleanup and delivery closeout checks
- `ops/issue_sync.py`, `adapters/integrations/github.py` — issue claim verification and pagination
- `core/probe_guard.py`, `core/probe_origin.py`, `core/resolution_audit.py`, `core/resolution.py`, `ops/resolution.py`, `ops/inspection.py`, `ops/reconcile.py`, `ops/usage.py` — historical `UNKNOWN` and sealed-record read-only protection
- `adapters/codex_cli.py`, `adapters/opencode_runtime.py` — read-only preflight/step helpers used by `routing/`

## Live Task Readiness Checklist

Before running a live authorized business task:

1. Select a low-risk target repository and explicit task contract (`task`, `revision`, `scope`, `criteria`, `endpoint`).
2. Confirm native CLI availability via `gateforge agents check --agent codex|opencode|agy`.
3. Provide an explicit `permit_id` via `DispatchGuard` for each authorized launch/resume (keep historical `UNKNOWN` records untouched).
4. Verify candidate commits/patches with `gateforge receive` / `gateforge assess`, run independent review with a read-only-capable reviewer whose native output provides verifiable `actual_model`, `session_id`, and `turn_id` (note: `codex-cli 0.180.0` `exec --ephemeral --json` enforces read-only execution but omits `model` and `turn_id`, so its output stays an unsigned reference and cannot alone satisfy M2 review sign-off), verify real CI, and gate final closeout on human confirmation.
