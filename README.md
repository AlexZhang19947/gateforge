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
  <img src="https://img.shields.io/badge/macOS%20%7C%20Linux%20%7C%20Windows-4493F8?style=flat" alt="Cross-platform" />
  <img src="https://img.shields.io/badge/runtime%20deps-0-10B981?style=flat" alt="Zero Runtime Dependencies" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" /></a>
</p>

<p align="center">
  <strong>A crash-safe delivery autopilot for AI coding agents</strong> — orchestrate Codex, OpenCode, Antigravity, DSH &amp; Pi in isolated worktrees with hard verification gates instead of fragile prompt rules.
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="docs/SETUP.md">Setup Guide</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="https://github.com/AlexZhang19947/gateforge-intake">GateForge Intake</a> ·
  <a href="#failure-path-acceptance-matrix-a01-a29">A01-A29 Matrix</a>
</p>

---

## Why GateForge?

- **Combine every AI subscription you already pay for**: Route Codex, OpenCode, Antigravity (Gemini / Claude), DSH, Pi & Claude Code from one external `models.json` — high-quota models write code while frontier models audit independently, with fail-closed `verify_actual_model` blocking silent upstream downgrades.
- **Crash-safe & merge-safe under real failures**: SQLite external WAL reconciles remote truth on `resume` (no duplicate PRs or double-merges), rebase invalidates stale approvals via `candidate_id`, and production gates stay hard-locked to `mandatory_human`.
- **Zero dependencies, zero repo pollution**: Pure Python ≥3.10 stdlib on macOS, Linux, and Windows. All state, CAS logs, and isolated worktrees stay outside your repository.

---

## Quick Start

### Option A: Agent-First (Recommended — 1 Prompt)
Install [`skills/gateforge/SKILL.md`](skills/gateforge/SKILL.md) into your agent (**Antigravity, Orca, Codex, OpenCode, Claude Code, DSH, or Pi**) and send:

> *"Install GateForge from `https://github.com/AlexZhang19947/gateforge`, run `gateforge init --project my-app` to auto-detect my local agents, verify with `gateforge doctor`, and preview a `--dry-run` plan without adding files to my repo."*

### Option B: Terminal CLI (macOS / Linux / Windows)
```bash
pip install git+https://github.com/AlexZhang19947/gateforge.git@v1.9.0
gateforge init --project my-app       # auto-detects local agents & prints Next Steps
gateforge doctor --project my-app     # checks Python, CLIs, models.json & profile
gateforge run --project my-app --goal "Fix validation" --dry-run
```

> **Next step →** Copy-paste model recipes (Codex-only, Claude-only, dual-engine, Orca + Antigravity) and Windows notes in **[`docs/SETUP.md`](docs/SETUP.md)**.

---

## Architecture & Ecosystem

```mermaid
flowchart LR
    U["Headless CLI / Orca Cockpit"] --> CORE["GateForge Core (SQLite WAL · Ordered Locks · 3 Contracts · Guardrails)"]
    CORE --> CLI["Built-in CLIs: Codex · OpenCode"]
    CORE --> HOST["Built-in Host: Orca + Antigravity (Gemini / Claude)"]
    CORE --> PLUG["Pluggable: DSH · Pi · Claude Code · Gemini CLI"]
    CORE --> EXT["GitHub REST · Staging Digest Probe"]
```

- **Read-only shadow audit**: `gateforge shadow-eval` checks high-risk paths, AST/regex test tampering, and redacted secret locations without touching your repo.
- **Isolated delivery & independent review**: `gateforge run --execute` works in an external worktree; `gateforge verify` isolates the auditor from executor prose; `gateforge open-pr --execute` creates PRs idempotently via WAL.
- **Stage 0 & sandbox**: `gateforge discuss` / `promote` runs blind multi-family RFC reviews; counterexamples run in a hardened `--network=none --read-only` container requiring `base PASS → head FAIL`.

---

## Failure-Path Acceptance Matrix (A01-A29)

Every core invariant is verified offline via fault-injection in [`tests/test_acceptance_matrix.py`](tests/test_acceptance_matrix.py) (**74 tests passing** across Python 3.10 / 3.11 / 3.12):
- **WAL & Crash Recovery (A01, A02, A17)** · **Locks & `owner_epoch` Fencing (A03–A05, A26, A28)** · **Candidate & Deployment Integrity (A06–A09, A20, A25)** · **Guardrails & Fail-Closed Model Checks (A10–A15, A19, A21, A22, A27, A29)**.

## Roadmap & Ecosystem

- **v1.8 – v1.9 (Shipped)**: Zero-dep SQLite WAL core, dual-engine adapters, `shadow-eval`, `run --execute` / `verify` / `open-pr`, Stage 0 `discuss` / `promote`, and container-isolated counterexample sandbox.
- **External Companion (Shipped)**: [**GateForge Intake**](https://github.com/AlexZhang19947/gateforge-intake) — read-only GitHub Issue triage + maintainer `gateforge:approved` delivery trigger.
- **v2.0 (Next)**: Offline forensic HTML report & empirical telemetry reviews.

## License
[MIT](LICENSE)
