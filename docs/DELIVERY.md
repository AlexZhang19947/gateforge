# Delivery, Authorization, and Safety Boundaries

This document describes the current security and authorization boundaries of GateForge.

## Passive Local Coordination

- `plan`, `register`, `receive`, `assess`, `rework`, `revoke`, and `status --task <task_id>` run without model CLIs, logins, or implicit network calls.
- They never write to target checkouts, never commit Git, never execute `--apply`, never run project tests, and never write to external platforms.
- Use a dedicated, private `--state-root` for local coordination databases. Do not mix them with legacy `state.db` files.
- Digests identify content only. Operator verification of authorship, provenance, isolation, and actual tool output remains mandatory before calling `receive --attest`.
- See [LOCAL.md](LOCAL.md) for envelope formats, evidence bundles, and rework rules.

## Guarded Native Agent Dispatch

- Every call through `DispatchGuard` requires `authorized=True` and a unique `permit_id`.
- Active writer leases are scoped to normalized, symlink-resolved workspace paths (at most one active writer per workspace).
- `owner_epoch` fences prevent stale callers from advancing state after handback or cancellation; late results after `cancel()` are rejected.
- Timeouts, exceptions, and ambiguous stream outcomes remain `UNKNOWN` (fail-closed) until verified by an operator.
- Built-in adapter read-only honesty:
  - `codex`: supports enforced read-only sandboxing (`-s read-only`) on fresh `--ephemeral` `codex exec --json` runs, but read-only execution is distinct from verifiable M2 review sign-off identity. `codex-cli 0.180.0` omits `model` and `turn_id` on `turn.completed` (surfaced via `agents check` advisory), `--ephemeral` sessions are not persisted for rework resume, and `codex exec resume` cannot enforce `-s read-only` (refused when `read_only=True`). Review runs missing native `actual_model` or `turn_id` remain `unsigned_reference` with an explicit reason — never signed off from `declared_model`, exit code `0`, or assistant `"PASS"` text.
  - `opencode`: `supports_read_only=False`; supports `opencode` and `opencode-go` channels; never fabricates `actual_model` from `declared_model`; reads back actual model and variant via `session.message.list` when event streams omit them; refuses `OPENCODE_DB=':memory:'` false-positives; treats `retry`/`error` streams as `unknown` with safe bounded diagnostics.
  - `agy`: direct CLI invocation without Orca; `--mode plan` is advisory planning, so `supports_read_only=False`.

## External Integrations & Cleanup Guards

- **Issue claim sync (`ops/issue_sync.py`)**: Verifies each sub-action (assignee, label, comment) individually. Partial or unconfirmed writes stay `UNKNOWN` in WAL rather than reporting overall success. Comment linkback pagination enforces page limits and duplicate-page stall detection.
- **Cleanup (`ops/closeout.py`)**: Requires explicit `owner_run_id` matching, refuses conflicting ownership or `auto_remove` containers, and never lists a target under `cleaned` without an executor callback and readback confirmation.
- **Merge gate (`ops/merge_gate.py`)**: Re-validates preconditions inside the lock (remote head, base, policy, CI, and lock TTL) and rejects drift.

## Historical Record Protection

- Existing legacy `UNKNOWN` probe records and sealed historical ledgers remain strictly read-only.
- `gateforge status --reconcile` never mutates SQLite state or worktrees.
- `gateforge invocation inspect` and `gateforge invocation resolve` are offline previews; `--apply` is unavailable in this build.
- `gateforge usage <run_id>` outputs redacted accounting only; optional `--rates` / `--billing` files remain local.
- Never resume, reset, delete, or import an in-flight legacy `UNKNOWN` task into a new local coordination ledger to bypass holds.
