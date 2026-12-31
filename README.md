<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
    <img src="docs/assets/banner-light.svg" alt="GateForge — Vendor-neutral coordination core and pluggable native agent CLIs" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml"><img src="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://github.com/AlexZhang19947/gateforge/releases/latest"><img src="https://img.shields.io/github/v/release/AlexZhang19947/gateforge?style=flat&color=0969DA" alt="Latest Release" /></a>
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
  <a href="docs/SETUP.md">Setup Guide</a> ·
  <a href="docs/LOCAL.md">Local Handoffs</a> ·
  <a href="docs/DELIVERY.md">Delivery Boundaries</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="CHANGELOG.md">Changelog</a> ·
  <a href="https://github.com/AlexZhang19947/gateforge-intake">GateForge Intake</a>
</p>

---

## Why GateForge

Multi-agent workflows often mix task tracking, vendor-specific logins, Git mutations, and self-reported test results in one place. GateForge keeps coordination separate from execution:

- **No model runtime required for coordination**: Register tasks, receive deliverables, verify Git commits or patches read-only, record independent review findings, and manage rework obligations without installing any model CLI or contacting the network.
- **Pluggable native agent CLIs**: Use built-in adapters (`codex`, `opencode`, `agy`) or register custom agents via runtime registration or Python entry points, without modifying core decision logic, SQLite schema, or CLI enums.
- **Evidence-first verification**: Every check, repro log, review finding, and rework decision is bound to exact content digests and candidate identities.
- **Zero repo footprint**: All configuration and ledgers live outside target repositories (`~/.config/gateforge/` and `~/.local/state/gateforge/`, or explicit private directories via `--config-root` / `--state-root`).

---

## Architecture

```mermaid
flowchart LR
    OP["Operator / Host Session<br/>(Goal, Scope, Approvals)"] --> CORE["GateForge Core<br/>plan / register / receive / assess / rework / revoke"]
    CORE --> OBS["Read-Only Observers<br/>Git commits, patches, scope & residue"]
    CORE --> DG["DispatchGuard<br/>Explicit permit_id, single-writer lease, epoch fence"]
    DG --> CODEX["codex<br/>(read-only sandbox supported)"]
    DG --> OC["opencode<br/>(opencode / opencode-go + session readback)"]
    DG --> AGY["agy<br/>(direct CLI, no Orca required)"]
    DG --> EXT["Custom Agent<br/>(runtime or entry_points)"]
    CODEX & OC & AGY & EXT --> CORE
    CORE --> END["Explicit Human Acceptance"]
```

See **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)** for layer responsibilities, retired modules, and retained historical safety protections.

---

## Quick Start

### Install

```bash
# Install from main (or pin a tag from GitHub Releases)
pip install git+https://github.com/AlexZhang19947/gateforge.git@main
gateforge --version
```

### 1. Passive Local Coordination (No Model CLI Required)

Use a dedicated, clean private `--state-root` for local coordination databases (do not mix with legacy `state.db` files).

```bash
gateforge --state-root /path/to/private-state plan --contract task.json --workspace /path/to/repo
gateforge --state-root /path/to/private-state register --contract task.json --workspace /path/to/repo --approve <CONTRACT_DIGEST>
gateforge --state-root /path/to/private-state receive <task_id> --input receipt.json --artifact patch.diff --workspace /path/to/repo
gateforge --state-root /path/to/private-state assess <task_id>
```

Full examples for reports, patches, autonomous commits, sequential review, rework, and evidence bundles are in **[`docs/LOCAL.md`](docs/LOCAL.md)**. For optional zero-invasion loose coupling from Crossproof `.trace/` artifacts into M2 `receive` envelopes, see **[`skills/gateforge-crossproof/SKILL.md`](skills/gateforge-crossproof/SKILL.md)** and **[`scripts/crossproof_bridge.py`](scripts/crossproof_bridge.py)**.

### 2. Pluggable Native Agent Checks

```bash
gateforge agents list
gateforge agents check --agent codex
gateforge agents check --agent opencode
gateforge agents check --agent agy
```

| Agent | Roles | Enforced `read_only` | Notes |
| :--- | :--- | :---: | :--- |
| `codex` | `implement`, `review`, `plan` | Yes (fresh exec) | Uses `codex exec --ephemeral --json -s read-only\|workspace-write`. Read-only sandboxing does not by itself satisfy M2 review sign-off: `codex-cli 0.180.0` omits `model` and `turn_id` on `turn.completed` (staying unsigned reference only), `--ephemeral` sessions are not persisted for resume, and `exec resume` cannot enforce `-s read-only`. |
| `opencode` | `implement`, `plan` | No | Supports `opencode` and `opencode-go` (`--model <provider/model>#<effort>`, `--title GateForge` for Go). Reads back `actual_model` / `actual_variant` via `session.message.list`. |
| `agy` | `plan`, `implement` | No | Direct `agy --print --output-format json` (no Orca dependency). `--mode plan` is advisory planning, not a read-only sandbox. |
| Custom | Any | Declared | Register via `AgentRegistry.register(...)` or the `gateforge.agents` entry point group. |

### 3. Read-Only Pre-flight & Risk Evaluation

```bash
gateforge init --project my-app
gateforge doctor --project my-app
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

See **[`docs/SETUP.md`](docs/SETUP.md)** for external configuration recipes and project profiles.

---

## CLI Command Reference

| Command | Purpose |
| :--- | :--- |
| `gateforge plan` / `register` / `receive` / `assess` / `rework` / `revoke` | Passive local coordination lifecycle (positional `<task_id>` for `receive`, `assess`, `rework`, `revoke`; zero model calls or implicit network access). |
| `gateforge agents list` / `agents check --agent <name>` | Inspect registered native agent adapters and honest capability declarations (no hardcoded agent enum). |
| `gateforge init --project <id> [--original-route]` | Initialize external config under `~/.config/gateforge/` without modifying target repositories or overwriting existing `models.json`. |
| `gateforge doctor [--project <id>]` | Static check of Python, local CLIs, `models.json`, and project profile. |
| `gateforge shadow-eval --project <id> --repo <k> [--base <ref>] [--head HEAD] [--track fast\|standard\|heavy] [--write-report]` | Read-only Git diff audit (high-risk paths, test-tampering warnings, secret scan). |
| `gateforge status [--task <id>] [--project <id>] [--reconcile]` | Inspect local tasks or legacy `state.db` runs (`--reconcile` is strictly read-only). |
| `gateforge invocation inspect\|resolve <attempt>` / `usage <run_id>` | Offline read-only inspection and redacted accounting for legacy runs. |
| `gateforge abort <run_id>` / `supersede <run_id> --by <id>` / `quota reset\|hint` | Legacy run state control and pool cooldown hints. |

> The former orchestration commands (`run`, `resume`, `discuss`, `drive`, `promote`, `verify`, `open-pr`) have been retired and removed from the CLI. Their historical implementation is archived at Git tag [`v2-legacy-archive`](https://github.com/AlexZhang19947/gateforge/tree/v2-legacy-archive).

---

## Safety Boundaries

- **Explicit Authorization**: `DispatchGuard` requires `authorized=True` and a unique `permit_id`, enforces a single active writer lease per normalized (symlink-resolved) workspace, fences `owner_epoch`, rejects late writes after `cancel()`, and keeps timeouts/exceptions in `UNKNOWN`.
- **Fail-Closed Identity & Provenance**: Neither `codex` nor `opencode` ever fabricates `actual_model` or `turn_id` from `declared_model`, exit code `0`, or assistant `"PASS"` prose. `codex` runs missing native `actual_model` or `turn_id` (including `codex-cli 0.180.0` `exec --json`) remain explicit unsigned references for review; `opencode` treats internal `retry`/`error` streams as `unknown` with safe diagnostics and refuses `OPENCODE_DB=':memory:'` false-positives.
- **No Implicit Side Effects**: Passive commands never commit Git, never run `--apply`, never execute project tests, and never write to external platforms.
- **Zero Dependencies & Zero Repo Footprint**: Pure Python ≥3.10 stdlib; all state and config live outside target repositories.
- **Verified Delivery Guards**: Issue-sync helpers verify every claim sub-action with paginated linkbacks; cleanup helpers refuse destructive removal without ownership matching and executor confirmation/readback.

See **[`docs/DELIVERY.md`](docs/DELIVERY.md)** for full safety and authorization boundaries.

---

## Verification

- Automated CI runs the offline unit, safety-guard, adapter, and repository-hygiene test suite across Python **3.10 / 3.11 / 3.12** on every push and pull request.
- Test coverage includes passive local coordination, pluggable agents (including zero-vendor-import AST checks, custom agent registration, concurrent permit races, symlink workspace conflicts, and OpenCode `session.message.list` readback parsing), issue-claim and cleanup safety checks, historical `UNKNOWN` read-only protection, and repository hygiene (zero third-party runtime dependencies, zero private paths or secrets).

## Contributors & Acknowledgments

- **[@qdb0704](https://github.com/qdb0704)** — Co-designer of the multi-model adversarial verification workflow and core design contributor.
- **[@Anne2046168](https://github.com/Anne2046168)** — First community user, early tester, and real-world workflow feedback contributor.

## License

[MIT](LICENSE)
