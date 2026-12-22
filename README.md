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
  <img src="https://img.shields.io/badge/runtime%20deps-0-10B981?style=flat" alt="Zero Runtime Dependencies" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" /></a>
</p>

<p align="center">
  <strong>Adversarial multi-model verification meets a crash-safe delivery control plane.</strong><br/>
  Don't let one AI rubber-stamp its own code — or let multi-agent chats drift out of control. GateForge orchestrates Codex, OpenCode, Antigravity, DSH &amp; Pi in isolated worktrees with <strong>blind cross-family red-teaming, evidence-only tribunal reviews, sandboxed counterexample vetoes, and SQLite WAL crash recovery</strong>.<br/>
  Runs headless in any terminal or agent — and pairs natively with <a href="https://github.com/stablyai/orca"><strong>Orca</strong></a> as a visual multi-agent cockpit.
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="#adversarial-multi-model-verification">Adversarial Verification</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#failure-path-acceptance-matrix-a01-a29">A01-A29 Matrix</a> ·
  <a href="#roadmap">Roadmap</a>
</p>

---

## Why Developers Switch to GateForge

- **True Multi-Model Adversary, Not AI Groupthink**: Single-model self-review rubber-stamps its own bugs, and multi-agent group chats converge on polite sycophancy. GateForge enforces **3 layers of structured opposition**: blind cross-family RFC reviews where models cannot see each other's answers, an evidence-only `VERIFY` tribunal stripped of executor prose, and a hardened no-network container sandbox where a counterexample earns veto power **only** by proving `base PASS → head FAIL`.
- **Turn All Your Existing AI Subscriptions Into One Engine**: Route Codex, OpenCode, Antigravity (Gemini / Claude), DSH, and Pi from one external `models.json`. Fast, high-quota models write routine code; touching high-risk paths automatically upgrades the run from `standard` to `heavy` track with frontier auditors — and fail-closed `verify_actual_model` blocks silent upstream downgrades.
- **Crash-Safe, Rebase-Safe & Oscillation-Proof**: Network drop mid-PR or mid-merge? SQLite WAL reconciles remote truth on `resume` so you never open duplicate PRs or double-merge. Rebase invalidates stale approvals automatically, CI triage separates product defects from broken baselines, repeated AI diff loops trigger `ARBITRATION_REQUIRED`, and production gates stay hard-locked to human approval.
- **Zero Dependencies, Zero Repo Pollution**: Pure Python >=3.10 standard library installs in 10 seconds. All SQLite state, redacted CAS logs, and isolated worktrees live outside your repository — start risk-free with read-only `gateforge shadow-eval`.

### Prompt-Only Rules vs. Multi-Agent Group Chats vs. GateForge

| Failure Mode | Prompt-Only / Group-Chat Agents | GateForge Control Plane |
| :--- | :--- | :--- |
| Self-review / sycophantic consensus | Models agree with prior prose or dismiss their own bugs | **3-Layer Adversarial Verification**: blind cross-family `discuss`, prose-stripped `VERIFY` tribunal, and Crossproof sandbox veto |
| Crash during `gh pr create` / `merge` | Duplicate PRs or blind retries | **External WAL** (`INTENT_RECORDED → DISPATCHED → UNKNOWN → RECONCILE`) with remote read-back |
| Concurrent controllers / human edit | Race conditions & silent overwrites | **SQLite `owner_epoch` CAS fencing** + `takeover` / `handback` + ordered short-lease locks |
| Stale approval after rebase | Blindly inherits old green check | **Unified `candidate_id`** (`base + head + merge_tree + canonical_diff`) invalidates stale evidence |
| Silent upstream model downgrade | Undetected | **Fail-closed `verify_actual_model`** + frozen per-run routing snapshot + auto-upgrade on high-risk diffs |
| Agent weakens tests / leaks secrets / loops | Hard to catch in large diffs | **`PreHandoffHook`**, `TamperGuard`, mandatory `Redactor`, CI triage (`UNKNOWN` never auto-green), and oscillation circuit-breaker |
| Business repo pollution | Extra dotfiles & state in Git | **Zero business-repo pollution** — all SQLite state, CAS & worktrees live outside your repo |

---

## Adversarial Multi-Model Verification

Most multi-agent harnesses let agents read each other's chain-of-thought and vote by persuasion. GateForge replaces persuasion with **isolation, source grounding, and reproducible execution proof**:

| Stage | Adversarial Mechanism | What It Eliminates |
| :--- | :--- | :--- |
| **Stage 0 · Blind Cross-Family RFC (`gateforge discuss`)** | Queries distinct model families independently with only the topic and read-only repo context — **sibling replies are never shown to other participants** — then synthesizes consensus, disagreements, and blind spots before `gateforge promote` turns approved items into `task_contract.v1`. | Anchoring bias and "first-speaker wins" sycophancy before a single line of code is written. |
| **Stage 2 · Evidence-Only Tribunal (`VERIFY` Loop)** | `slot:auditor` receives **only** the control-plane `base..head` git diff and `acceptance_criteria` — executor explanations are stripped. Every blocking finding must ground against `HEAD` source hashes (ungrounded blockers escalate to `ARBITRATION_REQUIRED`, never silently dropped); executors cannot self-dismiss blockers; repeated diff hashes trip the oscillation breaker. | Smooth-talking executors convincing reviewers to wave through broken code, and endless AI fix-break-fix loops. |
| **Stage 2+ · Hardened Crossproof Sandbox (`challenger_sandbox`)** | Runs challenger reproduction scripts inside an isolated container (`--network=none`, `--read-only`, `--cap-drop=ALL`, `--user 65534:65534`, `no-new-privileges`, `:ro` mounts, zero host credentials). A counterexample earns `VALIDATED_COUNTEREXAMPLE` (`veto_power=True`) **strictly when `base_sha PASS → head_sha FAIL` without timeouts**. | Hallucinated bug reports and rhetorical debates — only reproducible execution facts can veto a candidate. |

---

## Architecture

```mermaid
flowchart TD
    U["Headless CLI / Optional Desktop Host (Orca)"] --> CORE["GateForge Core (Python >=3.10 stdlib, 0 deps)"]

    subgraph CORE_BOX["Single-Transaction Control Plane"]
        DB["SQLite state.db (Orthogonal Phase x Status, WAL, Locks, owner_epoch)"]
        CTR["3 Versioned Contracts (task_contract, execution_handoff, verification_verdict)"]
        VER["Adversarial Verification (Blind Discuss, Evidence-Only Tribunal, Crossproof Sandbox, Grounding, Triage, TamperGuard, Redactor)"]
        RTE["Logical Slot Routing (Frozen Snapshots, Auto-Upgrade, Fail-Closed verify_actual_model)"]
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

> *"Install GateForge (`v1.9.0`) from `https://github.com/AlexZhang19947/gateforge`, initialize external config under `~/.config/gateforge/` for my current repository without adding any files to the repo, run `gateforge doctor`, and preview a `--dry-run` delivery plan."*

### Option B: Terminal CLI (Scripts, CI & Direct Shell)

```bash
# One-line install from the latest tagged release (zero third-party deps)
pip install git+https://github.com/AlexZhang19947/gateforge.git@v1.9.0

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

### 1. Blind Cross-Family Red-Team Review Before Coding
- **Say to your agent**: *"Run `gateforge discuss` on our new auth session rotation design so different model families critique it blindly, then promote the approved items into task contracts."*
- **What GateForge does**: Queries each configured model family in total isolation (no sibling replies leaked), persists a redacted RFC artifact summarizing consensus, disagreements, and blind spots, and converts approved items into `task_contract.v1` via `gateforge promote` without touching your repo.
- **What you get**: Real architectural blind spots surfaced up front instead of after 1,500 lines of AI-generated code.

### 2. Risk-Free Shadow Audit on an Existing Repo
- **Say to your agent**: *"Run a GateForge read-only shadow-eval on the latest backend commit and tell me if anything looks risky."*
- **What GateForge does**: Runs `gateforge shadow-eval --project my-app --repo backend --base HEAD~1 --head HEAD` with zero repo edits and zero model cost.
- **What you get**: Immediate visibility into high-risk path hits, deleted tests or weakened fixtures (`tamper_warnings`), and redacted secret locations (`path` + `rule` only).

### 3. Multi-Model Delivery with Auto-Upgrade & Isolated Audit
- **Say to your agent**: *"Use GateForge to dry-run a standard task to fix input validation; once I approve the route, execute it in an isolated worktree."*
- **What GateForge does**: Previews track & frozen model slots via `--dry-run` → on `--execute`, creates an isolated worktree under `~/.local/state/gateforge/worktrees/`, invokes your coder slot, enforces fail-closed `verify_actual_model`, commits on `gateforge/<run_id>`, runs `PreHandoffHook` local checks into redacted CAS, auto-upgrades to `heavy` track if high-risk paths were touched, and feeds only the `base..head` diff + acceptance criteria to the independent `slot:auditor`.
- **What you get**: Your main working tree stays 100% clean, your reviewer cannot be sweet-talked by the coder, and every gate artifact is recorded in SQLite.

### 4. Crash Recovery & Human Escape Hatch
- **Say to your agent**: *"The network dropped mid-PR — run `gateforge resume` to reconcile; or pause this run so I can hand-edit two lines."*
- **What GateForge does**: `resume` scans non-terminal WAL records (`INTENT_RECORDED / DISPATCHED / UNKNOWN / RECONCILE`) and probes remote state so PRs and merges are never duplicated. `takeover` verifies the active executor has stopped and bumps `owner_epoch`; `handback` re-runs `PreHandoffHook`, preserves review round counts, and marks human commits so AI oscillation detection never false-fires.

---

## Failure-Path Acceptance Matrix (A01-A29)

Every core invariant is verified offline via fault-injection tests in [`tests/test_acceptance_matrix.py`](tests/test_acceptance_matrix.py) — zero API keys or network calls required:

- **WAL & Crash Recovery (A01, A02, A17)**: Mid-PR-create crash, merge timeout, mid-`RECONCILE` crash, and partial GitHub/Linear closeout recovery without duplicate side effects.
- **Concurrency & Ownership Fencing (A03, A04, A05, A26, A28)**: Refusing `takeover` while executor is alive, concurrent `resume` `owner_epoch` CAS, legacy orchestrator mutex, `handback` round preservation, strict lock total order (`repo → domain → merge`), and monotonic TTL expiry.
- **Candidate Integrity & Deployments (A06, A07, A08, A09, A20, A25)**: New `candidate_id` invalidating stale verdicts/approvals, mid-verification staging overwrite (`SUPERSEDED`), immutable `artifact_digest` mismatch rejection, mandatory human production gate, and authorized `hotfix` path.
- **Adversarial Verification Guardrails (A10–A15, A19, A21, A22, A27, A29)**: Anti-self-dismissal, fixture-tampering warnings, out-of-diff `HEAD`-anchored grounding (never silently dropped), `UNKNOWN` CI triage (never auto-green), `PreHandoffHook` retry cap, mandatory `Redactor` scrubbing, frozen routing snapshots, and fail-closed `verify_actual_model`.

Run the full test suite locally (68 tests, < 5 seconds):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## Roadmap

- **v1.8.0 – v1.8.2 (Shipped)**: Zero-dep SQLite + WAL + ordered locks + 3 contracts + dual-engine adapters + read-only `shadow-eval` + end-to-end `run --execute` / `resume` + A01–A29 acceptance matrix.
- **v1.9.0 (Shipped)**: Automated `VERIFY` independent reviewer loop & WAL PR creation, Stage 0 `gateforge discuss` / `promote` (multi-family blind red-team review), and container-isolated Crossproof counterexample verification sandbox (68/68 tests passing).
- **v2.0 (Next)**: Offline forensic HTML dashboard, empirical telemetry reviews, and an external **Intake Trigger Bot** (`gateforge-intake`: automated read-only issue triage + maintainer-authorized delivery trigger).

## License

[MIT](LICENSE)
