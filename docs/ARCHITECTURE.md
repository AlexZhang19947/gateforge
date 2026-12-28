# GateForge 3.0 Architecture

GateForge is separating its **vendor-neutral coordination core** from **pluggable native agent CLIs** and **legacy v2 runtime paths**.

## Target Layers

1. **Passive local coordination core (M2)**
   - `gateforge.contracts.local`, `gateforge.core.decision`, `gateforge.storage.local`, `gateforge.observers.git`, `gateforge.local`
   - Zero model CLIs, zero logins, zero network access required.
   - Manages task revisions, immutable delivery receipts, read-only Git/patch verification, sequential independent review, rework obligations, and human acceptance.
   - See [LOCAL.md](LOCAL.md).

2. **Pluggable native agent layer (M3)**
   - `gateforge.agents.protocol`, `gateforge.agents.registry`, `gateforge.agents.dispatch` — stdlib-only, zero vendor or legacy imports.
   - Built-in independent CLI adapters:
     - `gateforge.agents.codex` — `codex exec` (read-only sandbox supported)
     - `gateforge.agents.opencode` — `opencode run --standalone --format json` (supports `opencode` and `opencode-go` channels with explicit `permit_id`; `supports_read_only=False`)
     - `gateforge.agents.agy` — direct `agy --print --output-format json` (no Orca dependency; `--mode plan` is advisory, `supports_read_only=False`)
   - Adding a 4th agent requires only an adapter, capability declaration, and registry/entry-point registration — **zero edits** to core decision logic, SQLite schema, other adapters, or CLI enums (`gateforge agents list`, `gateforge agents check --agent <name>`).

3. **Verified external safety guards (M4a)**
   - F1: safe checkpoint reads and mixed legacy history holds.
   - F2: atomic human ownership handback without premature epoch advance.
   - F3: per-sub-action GitHub issue claim verification, WAL `UNKNOWN` on partial/unconfirmed writes, and paginated linkback lookup.
   - F4: cleanup requires explicit ownership matching, refuses conflicting IDs / `auto_remove`, and never reports `cleaned` without an executor receipt or readback.

## Retired & Externalized Modules (M4b/M4c + Option A v2 Retirement)

The full v2 legacy stack is permanently archived at Git tag `v2-legacy-archive` (`a14d736`).

Removed from `src/gateforge/`:

| Former path | Disposition | Size |
|---|---|---:|
| `src/gateforge/adapters/guard.py` | Deleted (0 references) | 28 lines |
| `src/gateforge/adapters/integrations/staging.py` | Deleted (0 references) | 21 lines |
| `src/gateforge/adapters/go_authority.py` | Moved to `tests/labs/go_authority.py` | 161 lines |
| `src/gateforge/core/probe_plan.py` | Moved to `tests/labs/probe_plan.py` | 160 lines |
| `src/gateforge/core/resolution_schema.py` | Moved to `tests/labs/resolution_schema.py` | 135 lines |
| `src/gateforge/ops/probe_lab.py` | Moved to `tests/labs/probe_lab.py` | 292 lines |
| `src/gateforge/ops/resolution_lab.py` | Moved to `tests/labs/resolution_lab.py` | 494 lines |
| `src/gateforge/ops/drive.py` | Retired (archived at `v2-legacy-archive`) | 1,893 lines |
| `src/gateforge/ops/orchestrator.py` | Retired (archived at `v2-legacy-archive`) | 1,172 lines |
| `src/gateforge/ops/discuss.py` | Retired (archived at `v2-legacy-archive`) | 1,071 lines |
| `src/gateforge/adapters/crossproof.py` | Retired (archived at `v2-legacy-archive`) | 999 lines |
| `src/gateforge/ops/verify_and_pr.py` | Retired (archived at `v2-legacy-archive`) | 900 lines |
| `src/gateforge/adapters/go_runtime.py` | Retired (inline fail-closed custody guard kept in `core/model_invocation.py`) | 672 lines |
| `src/gateforge/adapters/orca_host.py` | Retired (archived at `v2-legacy-archive`) | 229 lines |
| `src/gateforge/adapters/opencode_cli.py` | Retired (replaced by `gateforge.agents.opencode`) | 92 lines |
| `src/gateforge/cli.py` | Stripped legacy `run`/`resume`/`discuss`/`drive`/`promote`/`verify`/`open-pr` | -800 lines |
| `src/gateforge/ops/doctor.py` | Removed `runtime_report`/`_probe` (kept static `run_doctor`) | -130 lines |

## Retained Safety & Compatibility Modules

- `ops/closeout.py` + `ops/merge_gate.py` + `ops/execution.py` (F4 cleanup & delivery closeout checks)
- `ops/issue_sync.py` + `adapters/integrations/github.py` (F3 issue claim verification & pagination)
- `core/probe_guard.py`, `core/probe_origin.py`, `core/resolution_audit.py`, `core/resolution.py`, `ops/resolution.py`, `ops/inspection.py`, `ops/reconcile.py`, `ops/usage.py` (historical `T5-A` `UNKNOWN` and sealed-record read-only protection)
- `adapters/codex_cli.py`, `adapters/opencode_runtime.py` (read-only preflight/step helpers used by `routing/`)

## M5 Readiness Checklist

Before running a live authorized business task:

1. Select a low-risk target repository and explicit task contract (`task`, `revision`, `scope`, `criteria`, `endpoint`).
2. Confirm native CLI availability via `gateforge agents check --agent codex|opencode|agy`.
3. Provide an explicit `permit_id` via `DispatchGuard` for each authorized launch/resume (keep historical `T5-A` `UNKNOWN` untouched).
4. Verify candidate commits/patches with `gateforge receive` / `gateforge assess`, run independent review with a read-only-capable reviewer (`codex`), verify real CI, and gate final closeout on human confirmation.
