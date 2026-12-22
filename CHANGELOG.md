# Changelog

All notable changes to GateForge are documented in this file.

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
