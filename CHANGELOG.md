# Changelog

All notable changes to GateForge are documented in this file.

## [3.1.0] - 2026-12-31

Adds an optional, zero-invasion loose-coupling bridge between Crossproof and GateForge v3.0 M2, along with fail-closed Codex 0.180.0 review identity attestation and evergreen documentation updates.

- **Optional Crossproof -> GateForge M2 Loose-Coupling Bridge (PR #23)**:
  - Added standalone Python ≥3.10 stdlib `scripts/crossproof_bridge.py` (zero runtime dependencies, zero modifications under `src/gateforge/`) that read-only verifies Crossproof v0.5.2 `.trace/<run_id>/` hash chains (`manifest.json`, `events.jsonl`, `cas/`) or standalone JSON summaries and emits deterministic GateForge M2 `receive` envelopes (`artifact` / `check` / `review`).
  - Fail-closed guarantees: strict whitelist `pass` verdict, `challenge -> review` defaults to `unsigned_reference_only=true` (refusing `--attest` until native identity + `actual_model` + isolation are verified), and always refuses auto-passing `manual`/`waiver` human gates.
  - Added opt-in workflow skill `skills/gateforge-crossproof/SKILL.md` covering Pre-dev (`crossproof guard/decide` -> `gateforge plan/register`) and Post-dev (`crossproof xray/gate/guard/challenge` -> `scripts/crossproof_bridge.py` -> `gateforge receive/assess`).
  - Added offline unit, static-hygiene, fail-closed tamper/identity, CLI subprocess, and M2 end-to-end tests in `tests/test_crossproof_bridge.py`.
  - Users without Crossproof installed can use GateForge identically with zero behavior or dependency changes.
- **Codex Review Identity Attestation Hardening (PR #22)**:
  - Enforced fail-closed review identity attestation and surfaced the Codex CLI 0.180.0 caveat where `actual_model` / `turn_id` are omitted.
- **Evergreen Documentation & Setup Refresh (PR #20, #21)**:
  - Refreshed `README.md`, `README.zh-CN.md`, `docs/LOCAL.md`, `docs/ARCHITECTURE.md`, and `skills/gateforge/SKILL.md` to stay evergreen and aligned with the current CLI.

## [3.0.0] - 2026-12-28

Major architecture release repositioning GateForge as a lightweight, vendor-neutral coordination core with pluggable native agent CLIs (stdlib-only, zero runtime dependencies).

- **Passive Local Coordination Core (M2, PR #11)**:
  - Added `plan`, `register`, `receive`, `assess`, `rework`, and `revoke` commands backed by an isolated v3 local store (`docs/LOCAL.md`).
  - Supports reports, patches, and autonomous commits with read-only Git/patch verification, sequential independent review, revision-bound rework obligations, and human acceptance gating.
  - Fixed F1 (safe checkpoint/receipt reads and mixed legacy history holds) and F2 (atomic human ownership handback).
- **Verified External Safety Guards (M4a, PR #12)**:
  - Fixed F3 (per-sub-action GitHub issue claim verification, WAL `UNKNOWN` on partial/unconfirmed writes, paginated comment lookup with stall/page-cap guards).
  - Fixed F4 (cleanup requires explicit owner matching, refuses conflicting IDs and `auto_remove`, and never reports `cleaned` without executor confirmation/readback).
- **Pluggable Native Agent Layer (M3, PR #13, #15–#17)**:
  - Added zero-vendor-dependency `src/gateforge/agents/` (`protocol`, `registry`, `dispatch`) plus independent `codex`, `opencode`, and direct `agy` (no Orca dependency) adapters.
  - Added `gateforge agents list` and `gateforge agents check --agent <name>` with no hardcoded agent enum; adding a 4th agent requires zero edits to core logic, DB schema, other adapters, or CLI enums.
  - Added OpenCode 2.x `session.message.list` readback for `actual_model` / `actual_variant` (including OpenCode 2.6.7 boundary cursor and omitted `sessionID` handling) and safe observability on `retry`/`error` streams while staying fail-closed.
  - Synced public `skills/gateforge/SKILL.md`.
- **Production Slimming & Legacy v2 Retirement (M4b/M4c + Option A, PR #14, #18)**:
  - Removed dead modules (`adapters/guard.py`, `adapters/integrations/staging.py`) and moved 5 synthetic rehearsal labs to `tests/labs/` (`docs/ARCHITECTURE.md`).
  - Archived the full v2 legacy stack permanently at Git tag **`v2-legacy-archive`** (`a14d736`), then retired `drive`, `orchestrator`, `discuss`, `verify_and_pr`, `go_runtime`, `crossproof`, `orca_host`, `opencode_cli`, and legacy CLI subcommands (`run`/`resume`/`discuss`/`drive`/`promote`/`verify`/`open-pr`).
  - Reduced `src/gateforge/` from **19,844 lines (v2.0.0 baseline) / 21,457 lines (peak)** to **13,565 lines (70 files)** and cut 3-Python GitHub Actions CI runtime from ~2m14s to ~24–30s.
  - Retained historical `UNKNOWN` / sealed-record read-only protections (`core/probe_guard.py`, `ops/inspection.py`, `ops/reconcile.py`, `ops/usage.py`, `ops/resolution.py`).

## [2.0.0] - 2026-12-25
- **Hardened Safety Foundation (Batch 1–2)**:
  - Atomic single-transaction verdict/lease commits, `owner_epoch + expected_phase` CAS fencing, and strict External WAL idempotency (`DISPATCHED`/`UNKNOWN`/`MANUAL_REQUIRED` never blind-redispatch).
  - Track-level executor timeouts, credential-stripped local checks, fail-closed `verify_actual_model`, and read-only orphan reconciliation (`gateforge status --reconcile`).
- **Continuous Delivery Drive (`gateforge drive`, Batch 3–4)**:
  - Added continuous multi-phase driver (`gateforge drive <run_id> --until scout|route_pre_review|implement|verify|pr|merge|staging|done`) backed by an exclusive SQLite driver lease (`drive:<run_id>`).
  - Lock-free CI/approval waiting, in-lock live remote `head_sha`/`base_branch`/approver/Required CI/TTL re-verification before serial merge, and mandatory human halt at `GATE_DONE` (`WAITING_HUMAN` / `PENDING_DONE`; never auto-confirms `CLOSED`).
- **Optional Zero-Awareness Crossproof Dual-Stage Adapter**:
  - Added optional Crossproof pre-check (`crossproof decide --json`) on `gateforge discuss` and post-verification (`crossproof verify --offline --json` / `crossproof xray --json`) on `gateforge verify` and `gateforge drive` (`--verifier none|auto|crossproof`, fail-closed on contract/parse/infra errors).
- **External Profile Layered Default Crossproof Policy**:
  - Added optional backward-compatible `crossproof` block in `profile.v1` (`enabled_tiers` default `["M", "L"]`, `enabled_risks` default `["high"]`, `discuss_verifier`, `verify_verifier`, `bin`, `auto_trace_dir` default `true`).
  - Added `--project` and `--risk` to `gateforge discuss`; `discuss`, `verify`, and `drive` auto-apply the profile policy when `--verifier` is omitted while explicit CLI `--verifier` always overrides.
  - Added `auto_trace_dir` binding for run-specific `.trace/<run_id>/` directories and `gateforge doctor` validation for configured Crossproof binaries.
- **Test Coverage**: 144 offline tests passing across `pytest` and `unittest` (0 skipped, 0 failed).

## [1.9.0] - 2026-12-22
- Added independent `VERIFY` reviewer loop (`gateforge.ops.verify_and_pr.run_independent_verify`): strict read-only auditor isolation (diff + acceptance criteria only), fail-closed `verify_actual_model`, `HEAD` grounding escalation, oscillation detection, and FSM verdict submission.
- Added WAL-protected idempotent PR creation (`open_pr_with_wal`) with `LegacyOwnershipGuard` and branch/production gate enforcement.
- Added Stage 0 blind multi-family RFC discussion & promotion (`gateforge.ops.discuss`, `gateforge discuss`, `gateforge promote`).
- Added hardened container-isolated counterexample sandbox command builder (`--network=none`, `--read-only`, `--cap-drop=ALL`, `--user 65534:65534`, `no-new-privileges`, `:ro` mounts) and strict Crossproof validator (`base PASS -> head FAIL` only).
- Aligned standard-track `orchestrator.py` model verification to emit `MODEL_UNVERIFIED_WARNING` without false-blocking while keeping `heavy` track fail-closed.

## [1.8.2] - 2026-12-22
- Added end-to-end delivery orchestrator (`gateforge.ops.orchestrator`): isolated git worktree creation, frozen routing snapshot, coder execution, fail-closed `verify_actual_model`, `PreHandoffHook` with redacted CAS, automatic track upgrade on high-risk path hits, and WAL `resume`.
- Wired `gateforge run --execute` and `gateforge resume <run_id>` in CLI.
- Calibrated `redactor.py` placeholder heuristics (`-synthetic` / `_synthetic` / `test-*` / variable expressions) while keeping high-confidence token detection strict.
- Added offline end-to-end test suite (`tests/test_orchestrator_e2e.py`).

## [1.8.1] - 2026-12-22
- Added read-only shadow diff evaluation (`gateforge shadow-eval`) covering high-risk paths, AST/regex test-tampering detection, secret findings attribution (path + rule only), and optional CI failure triage.

## [1.8.0] - 2026-12-22
- Initial zero-dependency core (`Python >=3.10` standard library):
  - Single-transaction SQLite store (`state.db`), redacted CAS, external side-effect WAL (`PLANNED -> INTENT_RECORDED -> DISPATCHED -> CONFIRMED|UNKNOWN -> RECONCILE -> terminal`), ordered short-lease locks, and `owner_epoch` fencing.
  - 3 versioned core contracts (`task_contract.v1`, `execution_handoff.v1`, `verification_verdict.v1`) with unified `candidate_id`.
  - Orthogonal FSM (`Phase x Status`), `takeover`/`handback`, `abort`/`supersede`, `hotfix`, and `production_gate: mandatory_human`.
  - Dual-engine adapters (`CodexCliAdapter`, `OpenCodeCliAdapter`, `OrcaHostAdapter`) with process-group timeout cleanup.
  - 29-case automated failure-path acceptance matrix (`A01-A29`) and repository hygiene guardrail tests.
