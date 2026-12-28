<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
    <img src="docs/assets/banner-light.svg" alt="GateForge — Vendor-neutral coordination core and pluggable native agent CLIs" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml"><img src="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/release-v3.0.0-0969DA?style=flat" alt="Release v3.0.0" />
  <img src="https://img.shields.io/badge/python-%3E%3D3.10-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/runtime%20deps-0-10B981?style=flat" alt="Zero Runtime Dependencies" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" /></a>
</p>

<p align="center">
  <strong>A lightweight, vendor-neutral coordination core with pluggable native agent CLIs.</strong><br/>
  Let agents execute autonomously using their own CLIs and logins — let GateForge manage task revisions, handoffs, read-only Git/patch verification, sequential independent review, guarded dispatch, and human acceptance. Pure Python ≥3.10 stdlib, zero runtime dependencies, zero repo pollution.
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="docs/ARCHITECTURE.md">Architecture</a> ·
  <a href="docs/LOCAL.md">Local Handoffs</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="CHANGELOG.md">Changelog</a> ·
  <a href="https://github.com/AlexZhang19947/gateforge-intake">GateForge Intake</a>
</p>

---

## What Changed in v3.0.0

GateForge **v3.0.0** separates coordination from model runtimes and retires the duplicated v2 orchestration stack (permanently archived at Git tag [`v2-legacy-archive`](https://github.com/AlexZhang19947/gateforge/tree/v2-legacy-archive)):

- **Passive Local Coordination Core (M2)**: Complete `plan → register → receive → assess → rework → revoke` workflows without installing any model CLI, logging in, or touching the network.
- **Pluggable Native Agent Layer (M3)**: Stdlib-only `gateforge.agents` (`protocol`, `registry`, `dispatch`) with independent `codex`, `opencode`, and direct `agy` adapters. Adding a 4th agent requires **zero edits** to core decision logic, SQLite schema, other adapters, or CLI enums.
- **Hardened Safety Guards (F1–F4)**: Safe legacy checkpoint reads, atomic human ownership handback, per-sub-action GitHub issue claim verification + paginated linkbacks, and ownership-verified cleanup receipts.
- **OpenCode 2.6.7 Verified Readback**: Automatically reads back `actual_model` and `actual_variant` via `session.message.list` (including 2.6.7 boundary cursor and omitted `sessionID` handling) and preserves safe observability on `retry`/`error` streams while staying fail-closed.
- **Dramatically Slimmer**: Production code dropped from **19,844 lines (v2.0.0)** to **13,565 lines (70 files)**, and 3-Python GitHub Actions CI dropped from **~2m14s** to **~20–26s**.

---

## Architecture

```mermaid
flowchart LR
    OP["Operator / Host Session<br/>(Goal, Scope, Approvals)"] --> CORE["GateForge Core (M2)<br/>plan / register / receive / assess / rework / revoke"]
    CORE --> OBS["Read-Only Observers<br/>Git commits, patches, scope & residue"]
    CORE --> DG["DispatchGuard (M3)<br/>Explicit permit_id, single-writer lease, epoch fence"]
    DG --> CODEX["codex<br/>(read-only sandbox supported)"]
    DG --> OC["opencode<br/>(opencode / opencode-go + session readback)"]
    DG --> AGY["agy<br/>(direct CLI, no Orca required)"]
    DG --> EXT["4th+ Agent<br/>(runtime or entry_points)"]
    CODEX & OC & AGY & EXT --> CORE
    CORE --> END["Explicit Human Acceptance"]
```

See **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)** for layer boundaries, retired modules, and retained historical safety protections.

---

## Quick Start

### Install

```bash
pip install git+https://github.com/AlexZhang19947/gateforge.git@v3.0.0
gateforge --version   # gateforge 3.0.0
```

### 1. Passive Local Coordination (No Model CLI Required)

Use a dedicated, clean private `--state-root` for v3 local coordination databases (do not mix with legacy v2 `state.db`).

```bash
gateforge --state-root /path/to/private-v3 plan --contract task.json --workspace /path/to/repo
gateforge --state-root /path/to/private-v3 register --contract task.json --workspace /path/to/repo --approve <CONTRACT_DIGEST>
gateforge --state-root /path/to/private-v3 receive <task_id> --input receipt.json --artifact patch.diff --workspace /path/to/repo
gateforge --state-root /path/to/private-v3 assess <task_id>
```

Full examples for reports, patches, autonomous commits, sequential review, and rework are in **[`docs/LOCAL.md`](docs/LOCAL.md)**.

### 2. Pluggable Native Agent Checks

```bash
gateforge agents list
gateforge agents check --agent codex
gateforge agents check --agent opencode
gateforge agents check --agent agy
```

| Agent | Roles | Enforced `read_only` | Notes |
| :--- | :--- | :---: | :--- |
| `codex` | `implement`, `review`, `plan` | Yes | Uses `codex exec --ephemeral --json -s read-only\|workspace-write`; `resume` requires an explicit `session_id`. |
| `opencode` | `implement`, `plan` | No | Supports `opencode` and `opencode-go` (`--model <provider/model>#<effort>`, `--title GateForge` for Go). Reads back `actual_model` / `actual_variant` via `session.message.list`. |
| `agy` | `plan`, `implement` | No | Direct `agy --print --output-format json` (no Orca dependency). `--mode plan` is advisory planning, not a read-only sandbox. |
| Custom | Any | Declared | Register via `AgentRegistry.register(...)` or the `gateforge.agents` entry point group. |

### 3. Read-Only Pre-flight & Risk Evaluation

```bash
gateforge doctor --project my-app
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

---

## CLI Command Reference

| Command | Purpose |
| :--- | :--- |
| `gateforge plan` / `register` / `receive` / `assess` / `rework` / `revoke` | Passive local coordination lifecycle (positional `<task_id>` for `receive`, `assess`, `rework`, `revoke`; zero model calls or implicit network access). |
| `gateforge agents list` / `agents check --agent <name>` | Inspect registered native agent adapters and honest capability declarations (no hardcoded agent enum). |
| `gateforge init --project <id>` | Initialize external config under `~/.config/gateforge/` without modifying target repositories. |
| `gateforge doctor [--project <id>]` | Static check of Python, local CLIs, `models.json`, and project profile. |
| `gateforge shadow-eval --project <id> --repo <k> [--base <ref>] [--head HEAD]` | Read-only Git diff audit (high-risk paths, test-tampering warnings, secret scan). |
| `gateforge status [--project <id>] [--reconcile]` | Inspect local tasks or legacy `state.db` runs (`--reconcile` is strictly read-only). |
| `gateforge invocation inspect\|resolve` / `usage <run_id>` | Read-only inspection and redacted accounting for legacy runs. |
| `gateforge abort` / `supersede` / `quota` | Legacy run state control and pool cooldown hints. |

> The retired v2 orchestration commands (`run`, `resume`, `discuss`, `drive`, `promote`, `verify`, `open-pr`) remain permanently archived at tag [`v2-legacy-archive`](https://github.com/AlexZhang19947/gateforge/tree/v2-legacy-archive).

---

## Safety Boundaries

- **Explicit Authorization**: `DispatchGuard` requires `authorized=True` and a unique `permit_id`, enforces single active writer lease per normalized (symlink-resolved) workspace, fences `owner_epoch`, rejects late writes after `cancel()`, and keeps timeouts/exceptions in `UNKNOWN`.
- **Fail-Closed Identity & Provenance**: `opencode` never fabricates `actual_model` from `declared_model`, treats internal `retry`/`error` streams as `unknown` while keeping safe diagnostics, and refuses `OPENCODE_DB=':memory:'` false-positives.
- **No Implicit Side Effects**: Passive commands never commit Git, never run `--apply`, never execute project tests, and never write to external platforms.
- **Zero Dependencies & Zero Repo Footprint**: Pure Python ≥3.10 stdlib; all state and config live outside target repositories.
- **F3 / F4 Verified Guards**: `ops/issue_sync.py` verifies every issue claim sub-action with paginated linkbacks; `ops/closeout.py` refuses cleanup without ownership matching and executor confirmation/readback.

---

## Verification

- **187 tests** across Python **3.10 / 3.11 / 3.12** in GitHub Actions (~20–26s per job).
- Covers M2 local coordination, M3 pluggable agents (including AST zero-vendor-import checks, 4th-agent plugin registration, 6-thread concurrent permit race, symlink workspace conflict, and OpenCode 2.6.7 `session.message.list` parsing), F1–F4 regressions, historical `UNKNOWN` read-only protection, and repo hygiene (zero third-party deps, zero private paths/secrets).

## Contributors & Acknowledgments

- **[@qdb0704](https://github.com/qdb0704)** — Co-designer of the multi-model adversarial verification workflow and core design contributor.
- **[@Anne2046168](https://github.com/Anne2046168)** — First community user, early tester, and real-world workflow feedback contributor.

## License

[MIT](LICENSE)
