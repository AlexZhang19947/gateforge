<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
    <img src="docs/assets/banner-light.svg" alt="GateForge — Crash-safe delivery autopilot for AI coding agents" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml"><img src="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-%3E%3D3.10-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/runtime%20deps-0-10B981?style=flat" alt="Zero Runtime Dependencies" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" /></a>
</p>

<p align="center">
  <strong>A crash-safe delivery autopilot for AI coding agents</strong> — orchestrate Codex, OpenCode, Antigravity, DSH &amp; Pi in isolated worktrees with hard verification gates instead of fragile prompt rules.<br/>
  Runs headless in any terminal or agent — and pairs natively with <a href="https://github.com/stablyai/orca"><strong>Orca</strong></a> as a visual multi-agent cockpit.
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#failure-path-acceptance-matrix-a01-a29">A01-A29 Matrix</a> ·
  <a href="#roadmap">Roadmap</a>
</p>

---

## Why Developers Switch to GateForge

- **Combine every AI subscription you already pay for**: Route Codex, OpenCode, Antigravity (Gemini / Claude), DSH, and Pi from one external `models.json` — fast, high-quota models write routine code while frontier models audit independently, with fail-closed `verify_actual_model` blocking silent upstream downgrades.
- **Crash-safe and merge-safe under real failures**: Network drop mid-PR or mid-merge? SQLite WAL reconciles remote truth on `resume` so you never open duplicate PRs or double-merge. Rebase invalidates stale approvals automatically, and production gates stay hard-locked to human approval.
- **Zero dependencies, zero repo pollution**: Pure Python >=3.10 standard library installs in 10 seconds. All state, CAS logs, and isolated worktrees stay outside your repository — start risk-free with read-only `gateforge shadow-eval`.

### Prompt-Only Rules vs. GateForge

| Failure Mode | Prompt-Only Rules | GateForge Control Plane |
| :--- | :--- | :--- |
| Crash during `gh pr create` / `merge` | Duplicate PRs or blind retries | **External WAL** (`INTENT_RECORDED → DISPATCHED → UNKNOWN → RECONCILE`) with remote read-back |
| Concurrent controllers / human edit | Race conditions & silent overwrites | **SQLite `owner_epoch` CAS fencing** + `takeover` / `handback` + ordered short-lease locks |
| Stale approval after rebase | Blindly inherits old green check | **Unified `candidate_id`** (`base + head + merge_tree + canonical_diff`) invalidates stale evidence |
| Silent upstream model downgrade | Undetected | **Fail-closed `verify_actual_model`** + frozen per-run routing snapshot |
| Agent weakens tests / leaks secrets | Hard to catch in large diffs | **`PreHandoffHook`**, AST/regex `TamperGuard`, and mandatory `Redactor` before CAS writes |
| Business repo pollution | Extra dotfiles & state in Git | **Zero business-repo pollution** — all SQLite state, CAS & worktrees live outside your repo |

---

## Architecture

```mermaid
flowchart TD
    U["Headless CLI / Optional Desktop Host (Orca)"] --> CORE["GateForge Core (Python >=3.10 stdlib, 0 deps)"]

    subgraph CORE_BOX["Single-Transaction Control Plane"]
        DB["SQLite state.db (Orthogonal Phase x Status, WAL, Locks, owner_epoch)"]
        CTR["3 Versioned Contracts (task_contract, execution_handoff, verification_verdict)"]
        VER["Verification Guardrails (PreHandoffHook, Grounding, Triage, TamperGuard, Redactor)"]
        RTE["Logical Slot Routing (Frozen Snapshots + Fail-Closed verify_actual_model)"]
    end

    CORE --> CORE_BOX
    CORE_BOX -->|"Default Automated Engine"| CLI["Headless CLIs: Codex CLI / OpenCode CLI / Custom CLI Pools"]
    CORE_BOX -->|"First-Class Optional Host"| HOST["OrcaHostAdapter: Antigravity (Gemini / Claude), Visual Takeover & Gates"]
    CORE_BOX -->|"Optional Integrations"| EXT["GitHub REST · Staging Digest Probe · Issue Trackers"]
```

---

## Agent & Runtime Ecosystem

GateForge separates the **control surface** (any terminal, Skill-enabled agent, or **[Orca](https://github.com/stablyai/orca)** as the recommended visual desktop cockpit) from the **execution engines** (headless CLIs by default, plus built-in `OrcaHostAdapter` for host-managed runtimes):

| Agent / Runtime | Integration Status | How GateForge Uses It |
| :--- | :--- | :--- |
| **Codex CLI** | Built-in (`CodexCliAdapter`) | Ephemeral headless execution (`--ephemeral`, `-s read-only`, reasoning effort) |
| **OpenCode CLI** | Built-in (`OpenCodeCliAdapter`) | Non-interactive JSONL execution (`--auto --format json`, multi-provider models) |
| **[Orca](https://github.com/stablyai/orca) + Antigravity** | Built-in (`OrcaHostAdapter`) · Recommended Host | First-class desktop cockpit & native `launch → send → wait → read` flow for Antigravity (Gemini / Claude) and visual takeover |
| **DSH (DeepSeek Harness)** | Detected in `doctor` · Configurable CLI/Host | Supported via Orca Host or headless CLI pool (`dsh --profile headless --json`) |
| **Pi / Claude Code / Gemini CLI / Cursor** | Pluggable (`ExecutorAdapter` / Orca Host) | Plug into `models.json` via Orca Host or custom CLI adapter implementing `ExecutorAdapter` |

---

## Quick Start

Core requires **Python ≥ 3.10** and **zero third-party runtime packages**. Choose how you prefer to drive GateForge:

### Option A: Agent-First (Recommended — 1 Prompt Setup)

Works with **Antigravity, [Orca](https://github.com/stablyai/orca), Claude Code, Codex, OpenCode, DSH, and Pi**.

> **Best experienced in [Orca](https://github.com/stablyai/orca)**: Drop [`skills/gateforge/SKILL.md`](skills/gateforge/SKILL.md) into `~/.agents/skills/gateforge/SKILL.md` to drive GateForge in natural language from one tab while inspecting isolated worktrees, diffs, terminals, and visual `takeover` side by side — with the built-in `OrcaHostAdapter` working out of the box. Any other Skill-capable agent works seamlessly too.

1. Install the bundled Agent Skill [`skills/gateforge/SKILL.md`](skills/gateforge/SKILL.md) into your agent's skills directory (for example `~/.agents/skills/gateforge/SKILL.md`).
2. Paste this prompt into your agent chat:

> *"Install GateForge from `https://github.com/AlexZhang19947/gateforge`, initialize external config under `~/.config/gateforge/` for my current repository without adding any files to the repo, run `gateforge doctor`, and preview a `--dry-run` delivery plan."*

### Option B: Terminal CLI (Scripts, CI & Direct Shell)

```bash
git clone https://github.com/AlexZhang19947/gateforge.git
cd gateforge
pip install -e .

# 1. Initialize external config (~/.config/gateforge/) without polluting your repo
gateforge init --project my-app

# 2. Verify Python, available CLIs, models.json, and project profile
gateforge doctor --project my-app

# 3. Preview track, frozen routing snapshot, and approval policy (zero side effects)
gateforge run --project my-app --goal "Fix boundary validation" --dry-run

# 4. Run non-blocking read-only shadow evaluation on any git diff
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

<details>
<summary>Sample <code>gateforge shadow-eval</code> output (read-only, redacted)</summary>

```json
{
  "schema_version": "shadow_eval.v1",
  "mode": "shadow_read_only",
  "base_ref": "HEAD~1",
  "head_ref": "HEAD",
  "high_risk_hits": [],
  "would_upgrade_to_heavy": false,
  "secret_findings": [],
  "secret_scan_ok": true,
  "tamper_warnings": []
}
```
</details>

---

## Real-World Workflows

### 1. Risk-Free Shadow Audit on an Existing Repo
- **Say to your agent**: *"Run a GateForge read-only shadow-eval on the latest backend commit and tell me if anything looks risky."*
- **What GateForge does**: Runs `gateforge shadow-eval --project my-app --repo backend --base HEAD~1 --head HEAD` with zero repo edits and zero model cost.
- **What you get**: Immediate visibility into high-risk path hits, deleted tests or weakened fixtures (`tamper_warnings`), and redacted secret locations (`path` + `rule` only).

### 2. Multi-Model Delivery in an Isolated Worktree
- **Say to your agent**: *"Use GateForge to dry-run a standard task to fix input validation; once I approve the route, execute it in an isolated worktree."*
- **What GateForge does**: Previews track & frozen model slots via `--dry-run` → on `--execute`, creates an isolated worktree under `~/.local/state/gateforge/worktrees/`, invokes your coder slot, enforces fail-closed `verify_actual_model`, commits on `gateforge/<run_id>`, runs `PreHandoffHook` local checks into redacted CAS, and auto-upgrades to `heavy` track if high-risk paths were touched.
- **What you get**: Your main working tree stays 100% clean and every gate artifact is recorded in SQLite.

### 3. Crash Recovery & Human Escape Hatch
- **Say to your agent**: *"The network dropped mid-PR — run `gateforge resume` to reconcile; or pause this run so I can hand-edit two lines."*
- **What GateForge does**: `resume` scans non-terminal WAL records (`INTENT_RECORDED / DISPATCHED / UNKNOWN / RECONCILE`) and probes remote state so PRs and merges are never duplicated. `takeover` verifies the active executor has stopped and bumps `owner_epoch`; `handback` re-runs `PreHandoffHook`, preserves review round counts, and marks human commits so AI oscillation detection never false-fires.

---

## Failure-Path Acceptance Matrix (A01-A29)

Every core invariant is verified offline via fault-injection tests in [`tests/test_acceptance_matrix.py`](tests/test_acceptance_matrix.py) — zero API keys or network calls required:

- **WAL & Crash Recovery (A01, A02, A17)**: Mid-PR-create crash, merge timeout, mid-`RECONCILE` crash, and partial GitHub/Linear closeout recovery without duplicate side effects.
- **Concurrency & Ownership Fencing (A03, A04, A05, A26, A28)**: Refusing `takeover` while executor is alive, concurrent `resume` `owner_epoch` CAS, legacy orchestrator mutex, `handback` round preservation, strict lock total order (`repo → domain → merge`), and monotonic TTL expiry.
- **Candidate Integrity & Deployments (A06, A07, A08, A09, A20, A25)**: New `candidate_id` invalidating stale verdicts/approvals, mid-verification staging overwrite (`SUPERSEDED`), immutable `artifact_digest` mismatch rejection, mandatory human production gate, and authorized `hotfix` path.
- **Verification Guardrails (A10–A15, A19, A21, A22, A27, A29)**: Anti-self-dismissal, fixture-tampering warnings, out-of-diff `HEAD`-anchored grounding (never silently dropped), `UNKNOWN` CI triage (never auto-green), `PreHandoffHook` retry cap, mandatory `Redactor` scrubbing, frozen routing snapshots, and fail-closed `verify_actual_model`.

Run the full test suite locally (56 tests, < 5 seconds):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## Roadmap

- **v1.8.0 – v1.8.2 (Shipped)**: Zero-dep SQLite + WAL + ordered locks + 3 contracts + dual-engine adapters + read-only `shadow-eval` + end-to-end `run --execute` / `resume` + A01–A29 acceptance matrix.
- **v1.9.0 (Shipped)**: Automated `VERIFY` independent reviewer loop & WAL PR creation, Stage 0 `gateforge discuss` / `promote` (multi-family blind red-team review), and container-isolated counterexample verification sandbox (68/68 tests passing).
- **External Ecosystem (Shipped)**: [**GateForge Intake**](https://github.com/AlexZhang19947/gateforge-intake) — standalone external intake trigger bot (automated read-only issue triage + maintainer `gateforge:approved` label trigger).
- **v2.0 (Next)**: Offline forensic HTML dashboard and empirical telemetry reviews.

## License

[MIT](LICENSE)
