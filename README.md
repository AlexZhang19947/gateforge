<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
    <img src="docs/assets/banner-light.svg" alt="GateForge — Adversarial multi-model verification meets a crash-safe delivery control plane" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml"><img src="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-%3E%3D3.10-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/macOS%20%7C%20Linux%20%7C%20Windows-4493F8?style=flat" alt="Cross-platform" />
  <img src="https://img.shields.io/badge/runtime%20deps-0-10B981?style=flat" alt="Zero Runtime Dependencies" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" /></a>
</p>

<p align="center">
  <strong>Adversarial multi-model verification meets a crash-safe delivery autopilot.</strong><br/>
  Don't let one AI rubber-stamp its own code — or let multi-agent chats drift out of control. GateForge orchestrates Codex, OpenCode, Antigravity, DSH &amp; Pi in isolated worktrees with <strong>3-layer adversarial verification and SQLite WAL crash recovery</strong>. Runs headless anywhere and pairs natively with <a href="https://github.com/stablyai/orca"><strong>Orca</strong></a> as a visual cockpit.
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="docs/SETUP.md">Setup Guide</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="https://github.com/AlexZhang19947/gateforge-intake">GateForge Intake</a> ·
  <a href="#3-layer-adversarial-verification">Adversarial Verification</a> ·
  <a href="#failure-path-acceptance-matrix-a01-a29">A01-A29 Matrix</a>
</p>

---

> **Current development build** · Live Go operations require independent host custody. External Crossproof execution is disabled on every platform pending verified isolation. The commands below describe supported interfaces and tagged releases. See [setup and current limits](docs/SETUP.md).

[Passive local handoffs](docs/LOCAL.md) support reports, patches, independent commits and sequential review without launching any agent. See [GateForge 3.0 architecture](docs/ARCHITECTURE.md) for the pluggable `agents/` layer, retired/externalized modules, and M5 readiness checklist.

> Development builds offer `init --original-route` for Orca coordination, Go coding and independent Codex review. Inspect the six cases in project doctor and `delivery_readiness` in the plan. Templates grant no execution rights. Accept a draft explicitly before passing one contract with `run --contract`.

## Why Developers Switch to GateForge

- **True Multi-Model Adversary, Not AI Groupthink**: Single-model self-review rubber-stamps its own bugs, and group-chat agents converge on polite sycophancy. GateForge enforces **3 layers of structured opposition** so models cannot talk each other into shipping broken code.
- **Unify All Your Existing AI Subscriptions**: Route Codex, OpenCode, Antigravity (Gemini / Claude), DSH, Pi & Claude Code from one external `models.json`. High-quota models write routine code; touching high-risk paths auto-upgrades to `heavy` track with frontier auditors — and fail-closed `verify_actual_model` blocks silent upstream downgrades.
- **Crash-Safe, Rebase-Safe & Human-Gated**: SQLite WAL reconciles remote truth on `resume` (no duplicate PRs or double-merges), rebase invalidates stale approvals via `candidate_id`, repeated AI loops escalate to human arbitration, and production deploys stay hard-locked to `mandatory_human`.
- **Zero Dependencies, Zero Repo Pollution**: Pure Python ≥3.10 stdlib on macOS, Linux, and Windows. All state, redacted CAS logs, and isolated worktrees stay outside your repository.

### Prompt-Only / Group-Chat Agents vs. GateForge

| Failure Mode | Prompt-Only / Group-Chat Agents | GateForge Control Plane |
| :--- | :--- | :--- |
| Self-review / sycophantic consensus | Models agree with prior prose or dismiss their own bugs | **3-Layer Adversarial Verification**: draft approval, prose-stripped `VERIFY`, sandbox veto |
| Crash during PR create / merge | Duplicate PRs or blind retries | **External WAL** with idempotency keys & remote read-back on `resume` |
| Concurrent edits / human takeover | Race conditions & silent overwrites | **SQLite `owner_epoch` CAS fencing**, `takeover`/`handback` & ordered short-lease locks |
| Stale approval after rebase | Blindly inherits old green check | **Unified `candidate_id`** automatically invalidates stale verdicts & approvals |
| Silent upstream model downgrade | Undetected | **Fail-closed `verify_actual_model`**, frozen routing snapshots & high-risk auto-upgrade |
| Weakened tests / secret leaks / loops | Easy to miss in large diffs | **`PreHandoffHook`**, `TamperGuard`, mandatory `Redactor`, CI triage & oscillation breaker |

---

## 3-Layer Adversarial Verification

1. **Design draft.** The `discuss` CLI captures constraints. Model-backed discussion is a separate Python interface. Use `promote --approve-draft` only after user approval.
2. **Layer 2 — Evidence-Only `VERIFY` Tribunal (`gateforge verify`)**: The independent auditor receives **only** the `base..head` diff and acceptance criteria — zero executor prose. Findings are anchored to `HEAD` (ungrounded blocking claims escalate to human review, never silently dropped), and executors cannot self-dismiss blockers.
3. **Layer 3 — Hardened Counterexample Veto Sandbox**: Untrusted PoCs run in a `--network=none --read-only --cap-drop=ALL --user 65534:65534` container with zero host credentials, earning veto power **only** by proving `base PASS → head FAIL` without timeouts.

---

## End-to-End Architecture

```mermaid
flowchart LR
    IN["Issue / Idea<br/>(Optional GateForge Intake)"] --> S0["Stage 0: Blind Discuss<br/>& Promote (RFC -> Contract)"]
    S0 --> EXEC["Isolated Worktree<br/>Coder Slot + PreHandoffHook"]
    EXEC --> VER["Evidence-Only VERIFY<br/>Auditor + Sandbox Veto"]
    VER -->|"Changes / Refuted"| EXEC
    VER -->|"Upheld"| PR["WAL Open PR &<br/>Serial Merge (CI Gate)"]
    PR --> DONE["Staging Digest Check /<br/>Human Prod Gate -> Done"]
```

**Built-in adapters**: Codex CLI · OpenCode CLI · Orca + Antigravity (Gemini / Claude).  
**Pluggable via `models.json` / Orca Host**: DSH · Pi · Claude Code · Gemini CLI · Cursor.

---

## Quick Start

### Option A: Agent-First (Recommended)
Install [`skills/gateforge/SKILL.md`](skills/gateforge/SKILL.md) into your agent, run the 1-prompt setup in **[`docs/SETUP.md`](docs/SETUP.md)**, then drive real work in plain language:
- **Pick up a GitHub Issue**: *"Use GateForge for Issue #42: run `--dry-run` first to show the track and model slots, then `--execute` through independent `verify`."*
- **Explore an idea first (Stage 0)**: *"Run `gateforge discuss` to draft a plan for adding an async export queue, then `promote` the finalized RFC into a task contract."*
- **Step in anytime**: *"Pause this run so I can edit a few lines (`takeover`)"* → *"I'm done, `handback` to GateForge to continue."*

### Option B: Terminal CLI (macOS / Linux / Windows)
```bash
# Install v2.0.0 (Batch 1–4 safety foundation, continuous `drive`, Crossproof adapter & layered profile policy)
pip install git+https://github.com/AlexZhang19947/gateforge.git@v2.0.0
# Or track latest main:
# pip install git+https://github.com/AlexZhang19947/gateforge.git@main

gateforge init --project my-app       # auto-detects local agents & prints Next Steps
gateforge doctor --project my-app     # checks Python, CLIs, models.json & profile
gateforge run --project my-app --goal "Fix validation" --dry-run
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

> **Layered External Profile Crossproof Policy (v2.0.0)**: Add an optional `crossproof` block in `~/.config/gateforge/profiles/<project>.json` (`enabled_tiers: ["M", "L"]`, `enabled_risks: ["high"]`, `discuss_verifier`, `verify_verifier`, `bin`, `auto_trace_dir: true`) so S-tier normal tasks stay lightweight (`none`) while M/L or `high`-risk tasks auto-enable Crossproof on `discuss --project <p>`, `verify`, and `drive`. The development build refuses to downgrade a required verifier. See [setup](docs/SETUP.md).

See the [delivery contract](docs/DELIVERY.md) for rework, evidence, recovery and runtime requirements.
### CLI Command Reference (`cli.py`)

| Command | Purpose & Safety Boundaries |
| :--- | :--- |
| `gateforge init --project <id>` / `doctor [--project <id>]` | Auto-detect local agents, write external `~/.config/gateforge/` templates (zero repo pollution), and verify Python/CLIs/config. |
| `gateforge discuss --topic "<q>" [--project <id>] [--tier S\|M\|L] [--risk normal\|high] [--write-rfc] [--verifier {none,auto,crossproof}] [--must ...] [--forbid ...] [--anchor ...] [--must-change ...]` | Build a draft for approval. Explicit options cannot cancel required verification. External verification still requires isolation. |
| `gateforge promote <rfc_id> [--approve-draft] --project <id> --repo <repo>` | Promote approved RFC items into `task_contract.v1` JSON. |
| `gateforge run --project <id> --goal "<g>" [--repo <k>] [--gh-issue <N>] [--tier S\|M\|L] [--risk normal\|high] [--timeout <sec>] (--dry-run \| --execute)` | Zero-side-effect plan preview (`--dry-run`) or live isolated-worktree delivery run (`--execute`) with WAL-backed issue claim/linkback. |
| `gateforge drive <run_id> [--until {scout,route_pre_review,implement,verify,pr,merge,staging,done}] [--ci-exit-code <N>] [--verifier {none,auto,crossproof}] [--max-steps <N>] [--dry-run]` | Continuously drive an existing run across local & external phases (default `--until verify`). The CLI stops at `--until pr`. Merge and deployment require a trusted Python controller. **`--until done` halts at `GATE_DONE` (`WAITING_HUMAN` / `PENDING_DONE`)** — never auto-sets `human_confirmed=True` or enters `CLOSED`. Enforces exclusive SQLite driver lease (`drive:<run_id>`), never holds merge lock while waiting for CI/approval, and re-verifies live remote `head_sha`, `base_branch`, approver, Required CI, and lock TTL before merging. |
| `gateforge verify <run_id> --ci-exit-code <N> [--ci-log-file <path>] [--verifier {none,auto,crossproof}] [--crossproof-trace-dir <dir>] [--crossproof-xray-target <path>] [--dry-run]` | Run independent prose-stripped `VERIFY` tribunal (live runs require explicit `--ci-exit-code`; no optimistic default). Optional Crossproof `verify --offline` / `xray` post-verification (`crossproof` fails closed). |
| `gateforge open-pr <run_id> [--dry-run \| --execute] [--base-branch <br>] [--title ...] [--body ...] [--human-prod-approved] [--human-hotfix-approved]` | Defaults to `--dry-run` (zero remote writes or WAL mutations). `--execute` dispatches idempotent PR creation via External WAL and enforces branch/production gates. |
| `gateforge status [--project <id>] [--reconcile]` | List runs in `state.db`. `--reconcile` runs **read-only orphan reconciliation** (inspects PIDs, worktrees, and WAL without mutating `state.db` or deleting worktrees). |
| `gateforge resume <run_id>` / `abort <run_id>` / `supersede <run_id> --by <id>` | Reconcile pending external WAL entries on recovery, or terminate/replace an active run and release locks/claims. |
| `gateforge shadow-eval --project <id> --repo <k> [--base <ref>] [--head HEAD]` | Read-only git diff audit (high-risk paths, test-tampering guard, secret redaction, CI triage). |
| `gateforge quota reset <pool>` / `quota hint <pool>=<pct>` | Manage model pool cooldowns and quota hints. |

> **Next step →** Agent setup prompt template, 4 subscription recipes, and Windows notes: **[`docs/SETUP.md`](docs/SETUP.md)**.

---

## Safety Foundation & Failure-Path Acceptance Matrix (A01-A29)

Every core invariant is verified offline via fault-injection in `tests/` (**144 tests passing** across Python 3.10 / 3.11 / 3.12, including [`tests/test_acceptance_matrix.py`](tests/test_acceptance_matrix.py)):
- **Atomic Control Plane & WAL (A01, A02, A17)**: Single-transaction SQLite verdict/lease commits, `owner_epoch + expected_phase` CAS fencing, and strict External WAL idempotency (`DISPATCHED`/`UNKNOWN`/`MANUAL_REQUIRED` never blind-redispatch).
- **Ordered Locks & Concurrency Safety (A03–A05, A26, A28)**: Exclusive per-run driver lease (`drive:<run_id>`), short-lease ordered locks, zero lock-holding during CI/approval waits, and `status --reconcile` read-only orphan inspection.
- **Candidate, CI & Deployment Integrity (A06–A09, A20, A25)**: Per-`candidate_id` CI binding, live remote `head_sha`/approver/CI re-verification at merge entry, and hard-locked `production_gate: mandatory_human`.
- **Adversarial Guardrails & Fail-Closed Checks (A10–A15, A19, A21, A22, A27, A29)**: Credential-stripped local checks, mandatory `Redactor` before CAS/disk writes, fail-closed `verify_actual_model`, and fail-closed Crossproof contract validation.

## Roadmap & Ecosystem

- **v1.8 – v1.9 (Shipped)**: Zero-dep SQLite WAL core, dual-engine adapters, `shadow-eval`, `run --execute` / `verify` / `open-pr`, Stage 0 `discuss` / `promote`, and container-isolated counterexample sandbox.
- **v2.0.0 (Shipped)**: Hardened safety foundation (atomic verdict/lease, track timeouts, `status --reconcile`, WAL/FSM/gate hardening), continuous `gateforge drive --until ...` with mandatory human `GATE_DONE` halt, optional zero-awareness Crossproof adapter (`discuss`/`verify`/`drive`), and external profile layered default Crossproof policy (`enabled_tiers`, `enabled_risks`, `auto_trace_dir`).
- **External Companion (Shipped)**: [**GateForge Intake**](https://github.com/AlexZhang19947/gateforge-intake) — read-only GitHub Issue triage + maintainer `gateforge:approved` delivery trigger.
- **v2.1 (Next)**: Offline forensic HTML dashboard & empirical telemetry reviews.

## Transparency & Non-Goals

- **No Black-Box Routing**: `gateforge init` explains every detected tool, role/model/effort assignment, and your honest diversity tier (`cross_family` vs `same_family`).
- **Zero Telemetry & Zero Repo Footprint**: Only providers in `allowed_providers` see your code; all logs are redacted; 0 personal files are added to your repo.
- **Hard Boundaries**: Never stores/uploads API keys, never bypasses branch protection, never auto-deploys production (`mandatory_human`), and never runs untrusted PoCs outside a hardened no-network container.

## Model usage

Use `gateforge usage RUN_ID` to inspect a redacted, read-only summary of delivery attempts.
[Accounting and evidence](docs/SETUP.md#accounting-for-one-run) covers optional price and receipt files.

## Contributors & Acknowledgments

- **[@qdb0704](https://github.com/qdb0704)** — Co-designer of the multi-model adversarial verification workflow and core design contributor.
- **[@Anne2046168](https://github.com/Anne2046168)** — First community user, early tester, and real-world workflow feedback contributor.

## License
[MIT](LICENSE)
