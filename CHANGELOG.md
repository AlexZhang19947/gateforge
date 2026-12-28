# Changelog

All notable changes to GateForge are documented in this file.

## Unreleased

- Preserve the original roles with a packaged template, expose static readiness per risk and tier, and carry a promoted task into planning and execution.
- Reject unverifiable budget windows, mismatched native tools and duplicate transfers in Go protocol checks. Keep live OpenCode and Go blocked.
- Separate infrastructure failures from implementation defects, validate review coverage and prevent reviewer-supplied rulings. Manual findings cannot authorize release.
- Treat matched Crossproof requirements as mandatory by default. Validate remote acknowledgements before confirming writes. Require revision-bound approvals, required check evidence and deployment receipts.

- Keep resource release and cancellation atomic, reconcile one consistent inventory and validate completion evidence before ignoring old probe holds.
- Disable external Crossproof execution on all platforms until independent isolation is available. Guard issue lookups and delivery dispatches and validate the fallback before switching pools.
- Block live Go startup without independent host custody. Preserve sealed attempts in static reports and rehearse paired approval, capacity and crash recovery on disposable ledgers.
- Preview evidence for an unresolved Go probe with `invocation resolve`. The CLI keeps all holds in place. Migration, approval consumption and seal recovery are exercised only on disposable test ledgers.
- Inspect model attempts from offline snapshots and reject unresolved Go scope before metadata startup. Unmanaged OpenCode now refuses inherited native execution.
- Pre-name Go sessions to avoid automatic title requests. Record bounded hook denial codes without changing retry permissions.
- Aligned standalone Go preflight with the OpenCode 2.6.7 sandbox, plugin catalog and usage API.
- Added per-attempt usage evidence and the read-only `gateforge usage` report with separate provider, reference price, subscription and cash fields.
- Indexed offline model acceptance criteria and regression tests in [the evidence registry](docs/acceptance.json).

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
