---
name: gateforge
description: Route software delivery orchestration, pre-flight checks, shadow diff evaluation, and run management to the `gateforge` CLI. Use when running doctor, shadow-eval, dry-run, execute/resume/abort/supersede delivery runs, or updating model pool quota hints.
---

# GateForge CLI Router

`gateforge` is a zero-dependency Python >=3.10 deterministic delivery control plane (config in `~/.config/gateforge/`, state in `~/.local/state/gateforge/`). Never pollute target repositories with personal state or secrets.

## Development build

Use `init --original-route` only when initializing the original collaboration profile. Keep existing roles. Check `delivery_readiness` and project doctor before starting. OpenCode, Go and external Crossproof remain blocked without trusted execution boundaries. A static plan cannot authorize a model request. Every RFC starts as a draft. Model suggestions never grant approval. Use `--approve-draft` only after explicit confirmation. Pass a single task with `run --contract <file>` in place of `--goal`.

## Core Verbs

- **Auto-detect local agents & initialize external config**:
  `gateforge init --project <project>` (detects installed CLIs/hosts and prints assigned slots + Next Steps; see `docs/SETUP.md` to customize)
- **Environment & config self-check (read-only)**:
  `gateforge doctor --project <project>`
- **Shadow diff evaluation (read-only, non-blocking)**:
  `gateforge shadow-eval --project <project> --repo <repo> [--base <ref>] [--head HEAD] [--write-report]`
- **Zero-side-effect plan preview**:
  `gateforge run --project <project> --repo <repo> [--gh-issue <N>] --goal "<goal>" [--tier S|M|L] [--risk normal|high] --dry-run`
- **Start live isolated-worktree delivery run** (only when explicitly authorized; `--gh-issue <N>` auto-claims Assignee + posts idempotent linkback via WAL):
  `gateforge run --project <project> --repo <repo> [--gh-issue <N>] --goal "<goal>" [--tier S|M|L] [--risk normal|high] [--task-kind feature|bugfix|refactor|chore|hotfix] --execute`
- **Independent verification, continuous drive & WAL PR creation**:
  `gateforge verify <run_id> --ci-exit-code <code> [--verifier none|auto|crossproof] [--dry-run]`
  After changes are requested, obtain explicit approval for the exact verdict before using `--approve-rework VERDICT_ID`. Supply fresh candidate-bound `--ci-evidence` JSON on subsequent rounds. Keep legacy manual checkpoints sealed.
  `gateforge drive <run_id> [--until scout|route_pre_review|implement|verify|pr|merge|staging|done] [--ci-exit-code <code>] [--verifier none|auto|crossproof] [--dry-run]` (`--until done` halts at `GATE_DONE` awaiting explicit human confirmation)
  `gateforge open-pr <run_id> [--base-branch <branch>] [--dry-run | --execute]` (defaults to `--dry-run` and profile `default_base_branch`; hard-blocks accidental PRs to `main` under `two_stage_promotion`)
- **Inspect / reconcile / recover / stop runs**:
  `gateforge status [--project <project>] [--reconcile]` (`--reconcile` is strictly read-only orphan inspection)
  `gateforge resume <run_id>`
  `gateforge abort <run_id> --reason "<reason>"`
  `gateforge supersede <run_id> --by <new_run_id>`
- **Stage 0 blind RFC discussion & contract promotion**:
  `gateforge discuss --topic "<topic>" [--project <project>] [--tier S|M|L] [--risk normal|high] [--write-rfc] [--verifier none|auto|crossproof] [--must ...] [--forbid ...] [--anchor ...]`
  `gateforge promote <rfc_id> [--approve-draft] --project <project> --repo <repo>`
- **Layered Crossproof policy (external profile)**:
  Optional `crossproof` block in `~/.config/gateforge/profiles/<project>.json` (`enabled_tiers: ["M", "L"]`, `enabled_risks: ["high"]`, `discuss_verifier`, `verify_verifier`, `bin`, `auto_trace_dir: true`) auto-enables Crossproof on M/L or `high`-risk tasks while keeping S-tier normal tasks lightweight (`none`). A matched required verifier cannot be downgraded. Treat a blocked route as unavailable.
- **Quota calibration**:
  `gateforge quota reset <pool>`
  `gateforge quota hint <pool>=<pct>`

## Safety Boundaries

1. Run `gateforge doctor` or `--dry-run` before first live execution on a project.
2. After `gateforge init` or `--dry-run`, clearly present the role/agent/model/effort assignment rationale, honest diversity tier (`cross_family` vs `same_family`), and upcoming human gates to the user before running `--execute`.
3. Never bypass `production_gate: mandatory_human`, never commit secrets, and never run destructive cleanup without explicit user authorization.
