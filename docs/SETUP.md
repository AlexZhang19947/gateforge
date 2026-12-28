# GateForge Setup & Configuration Guide

> **v3.0.0 note**: GateForge v3.0.0 replaces the legacy v2 `run`/`drive`/`discuss`/`verify`/`open-pr` CLI commands with the passive local coordination core ([`LOCAL.md`](LOCAL.md)) and pluggable `gateforge.agents` layer ([`ARCHITECTURE.md`](ARCHITECTURE.md)). Sections below that reference v2 commands are kept for historical reference (full v2 stack is archived at tag `v2-legacy-archive`).


Configure GateForge for your own AI subscriptions and repositories in under 2 minutes (macOS, Linux, and Windows).

---

**Development build restrictions.** Live Go is unavailable without host custody.
Crossproof decide, verify and xray execution is disabled on every platform.
Installing the binary or providing a custom runner does not grant execution.
An explicitly required verifier stops the operation. Keep that requirement
in place until independent isolation is available. Local parsing and testing
recorded outputs remain available.

## 1. Fastest Way: Copy-Paste Prompt for Your Agent

Replace the 3 `<placeholders>` below and send this prompt to **Antigravity, Orca, Codex, OpenCode, Claude Code, DSH, or Pi**:

```text
Please install and configure GateForge for my project without adding any personal files to my repository:
1. Install GateForge v2.0.0 (`pip install git+https://github.com/AlexZhang19947/gateforge.git@v2.0.0`; Python >= 3.10, zero runtime deps, includes `drive`, `status --reconcile`, `--verifier crossproof`, and layered profile Crossproof policy).
2. Run `gateforge init --project <my-project>` to auto-detect my installed CLIs/hosts.
3. Update `~/.config/gateforge/models.json` to match my subscriptions:
   - My subscriptions / agents: <e.g., Codex + OpenCode / Claude Code only / Orca + Antigravity>
   - Preferred coder model: <e.g., opencode-go/deepseek-v4.1-flash or gpt-6.3-astra>
   - Preferred independent auditor model: <e.g., gpt-6.3-astra or claude-opus-5-5>
4. Update `~/.config/gateforge/profiles/<my-project>.json`:
   - Local repo path: <e.g., /path/to/my-repo or C:\Users\me\code\my-repo>
   - Branch topology: <trunk_based (main) or two_stage_promotion (develop -> main)>
   - Local L1 check command: <e.g., pytest -q or npm test>
5. Run `gateforge doctor --project <my-project>` and `gateforge run --project <my-project> --goal "Smoke check" --dry-run`.
6. Report back to me in plain language with:
   - A table of **Role (`coordinator`/`coder`/`auditor`) → Agent/Pool → Model → Effort → Why**;
   - My honest **Diversity Tier** (`cross_family` vs `same_family`) and what it means;
   - **Data & Footprint confirmation** (`allowed_providers`, 0 files added to my repo, and which line of `models.json` to edit if I want to swap models or lower effort).
```

> **Cross-platform note**: `~/.config/gateforge/` resolves to `%USERPROFILE%\.config\gateforge\` on Windows. `chmod 600` is only needed on macOS/Linux.

---

## 2. After Setup: Driving Real Issues & Tasks with Your Agent

> **Tip**: Install [`skills/gateforge/SKILL.md`](../skills/gateforge/SKILL.md) into your agent (Orca, Claude Code, Codex, Antigravity, Cursor, etc.) so it automatically follows the GateForge control plane whenever you mention `gateforge`.

Copy and fill in the `<placeholders>` below when starting real work:

### A. Pick up a real GitHub Issue or concrete task
```text
Use GateForge for project `<my-project>` to implement Issue #<N> (<brief goal>):
1. Run `gateforge run --project <my-project> --repo <repo-key> --gh-issue <N> --goal "<goal>" --dry-run` first and show me the track, target base branch (`target_base_branch`), issue claim status, model slots, and lock plan.
2. Wait for my confirmation before running with `--execute` (passing `--gh-issue <N>` automatically claims the GitHub Assignee and posts an idempotent linkback comment).
3. After implementation, run `gateforge verify <run_id> --ci-exit-code <N> [--verifier none|auto|crossproof]` (independent evidence-only review) and `gateforge open-pr <run_id> --execute` (defaults to `--dry-run`; uses `default_base_branch` from profile, or pass `--base-branch <branch>`), or continuously advance via `gateforge drive <run_id> --until pr` (note: `--until done` halts at `GATE_DONE` awaiting explicit human confirmation), then stop and report the PR URL + verdict to me (do not merge yet).
```

### B. Start from a rough idea or architecture trade-off (Stage 0)
```text
Before writing any code, run `gateforge discuss --topic "<idea or RFC question>" --write-rfc [--verifier none|auto|crossproof]` to draft the proposal, constraints and open decisions.
Show the draft for review. Once I approve, run `gateforge promote <rfc_id> --approve-draft --project <my-project> --repo <repo-id>` to turn it into a task contract.
```

### C. Inspect orphans, recover after crash, or hand off to human gates
- **Read-only orphan reconciliation**: *"Run `gateforge status --reconcile` to inspect PIDs, worktrees, and WAL entries without mutating `state.db` or deleting worktrees."*
- **Recover after interruption**: *"Run `gateforge resume <run_id>` to reconcile WAL state and continue."*
- **Human takeover / handback / final closeout**: Control-plane state-machine operations (`takeover`, `handback`, `confirm_done`) preserve `owner_epoch` fencing and keep `GATE_DONE -> CLOSED` strictly human-confirmed (`drive --until done` stops at `WAITING_HUMAN`).

---

## 3. Copy-Paste `models.json` Recipes (Manual Reference)

Edit `~/.config/gateforge/models.json` anytime to swap models globally without touching any business repo.

### Recipe A: Codex Only (Single Subscription)
```json
{
  "schema_version": "models.v1",
  "pools": {
    "codex": { "engine": "cli", "provider": "openai", "family": "openai", "command": ["codex", "exec"], "allowed_data_tiers": ["public", "private"] }
  },
  "slots": {
    "slot:coordinator": { "pool": "codex", "model": "gpt-6.3-astra", "effort": "medium" },
    "slot:coder":       { "pool": "codex", "model": "gpt-6.3-astra", "effort": "medium" },
    "slot:auditor":     { "pool": "codex", "model": "gpt-6.3-astra", "effort": "high" }
  }
}
```

### Recipe B: Claude Code Only
```json
{
  "schema_version": "models.v1",
  "pools": {
    "claude_cli": { "engine": "cli", "provider": "anthropic", "family": "anthropic", "command": ["claude", "-p"], "allowed_data_tiers": ["public", "private"] }
  },
  "slots": {
    "slot:coordinator": { "pool": "claude_cli", "model": "claude-sonnet-5-5", "effort": "medium" },
    "slot:coder":       { "pool": "claude_cli", "model": "claude-sonnet-5-5", "effort": "medium" },
    "slot:auditor":     { "pool": "claude_cli", "model": "claude-opus-5-5",   "effort": "high" }
  }
}
```

### Recipe C: Dual-Engine (OpenCode Coder + Codex Auditor)
```json
{
  "schema_version": "models.v1",
  "pools": {
    "opencode": { "engine": "cli", "provider": "opencode", "family": "deepseek", "command": ["opencode", "run", "--standalone", "--format", "json"], "allowed_data_tiers": ["public", "private"] },
    "codex":    { "engine": "cli", "provider": "openai",   "family": "openai",   "command": ["codex", "exec"], "allowed_data_tiers": ["public", "private"] }
  },
  "slots": {
    "slot:coordinator": { "pool": "codex",    "model": "gpt-6.3-astra",                  "effort": "medium" },
    "slot:coder":       { "pool": "opencode", "model": "opencode-go/deepseek-v4.1-flash", "effort": "high" },
    "slot:auditor":     { "pool": "codex",    "model": "gpt-6.3-astra",                  "effort": "high" }
  }
}
```

### Recipe D: Full Multi-Subscription (Orca + Antigravity + OpenCode + Codex)
See [`profiles.example/models.example.json`](../profiles.example/models.example.json) — routes `slot:coordinator` to Orca/Antigravity (Gemini/Claude), `slot:coder` to OpenCode, and `slot:auditor` to Codex.

---

## 4. Minimum 4 Fields in `profiles/<project>.json`

1. **`repos.<key>.local_path` & `default_base_branch`**: Local repo path and target branch (`main` or `develop`).
2. **`release_topology.mode`**: `"trunk_based"` or `"two_stage_promotion"` (`production_gate` is always hard-locked to `"mandatory_human"`).
3. **`verification.l1_commands`**: Fast local test/lint command executed by `PreHandoffHook`.
4. **`allowed_providers`**: Provider whitelist from `models.json` permitted to inspect this repo.

## 5. Transparency, Privacy & Boundaries

- **Assignment Rationale (`gateforge init`)**: Every `init` prints `assignment_explanation` — which local tools were detected/missed, why each role got its model and effort level, whether you have `cross_family` or `same_family` adversarial coverage, and how to override `~/.config/gateforge/models.json`.
- **Data Boundary & Zero Telemetry**: GateForge sends **zero telemetry** anywhere. Only providers explicitly listed in `allowed_providers` receive repo context; all CAS logs and trace artifacts pass through `Redactor` before writing to disk.
- **Zero-Surprise Local Footprint & Clean Uninstall**:
  - Writes only to `~/.config/gateforge/` (config) and `~/.local/state/gateforge/` (SQLite WAL + isolated worktrees) — **0 files added to your repository**.
  - Clean uninstall anytime: `pip uninstall gateforge` and delete those two directories.
- **Cost & Human-Gate Preview**: `--dry-run` shows the track, model slots, high-risk auto-upgrade triggers, and mandatory human gates before any live model call or GitHub write happens.
- **What GateForge Will NEVER Do**: Never stores or uploads your API keys; never bypasses GitHub branch protection; never auto-deploys to production (`mandatory_human` is hard-locked); never auto-runs untrusted counterexample code without a hardened `--network=none` container.

## 6. Quick Troubleshooting (macOS / Linux / Windows)

- **Python < 3.10**: Verify `python3 --version` (or `py -3 --version` on Windows) is `>= 3.10`.
- **GitHub auth**: Run `gh auth login` (or set `GITHUB_TOKEN` / `GH_TOKEN`) before `gateforge open-pr --execute`.
- **Re-check anytime**: Run `gateforge doctor --project my-app` → `gateforge run --project my-app --goal "test" --dry-run`.

### Execution evidence and compatibility

The provider or an explicit compatible adapter selects the executor. Renaming a pool never selects a different CLI. Configure OpenCode with a qualified model and matching effort. The adapter uses standalone mode and an explicit variant. Read-only OpenCode work requires the dedicated Go runtime below. Verify the runtime on the target platform before handing it business data.

OpenCode verification requires a complete ordered set of observed assistant steps from the same session and native message IDs. A partial page, unknown step, retry, auxiliary model event or inconsistent identity prevents handoff. Evidence covers observed steps only. Vendor revision and billing may remain unknown. Keep the original worktree and receipts on any failure. A legacy run missing candidate evidence requires manual reconciliation.

The Python review override requires explicit permission, a matching candidate ID, actor, reason and authorization reference. It produces a distinct override receipt. The caller is responsible for authenticating the approver. PR creation requires a current upheld verdict, matching candidate and branch, and valid authority. Preview commands do not prove execution readiness.

### Recover a delivery model call

Run `gateforge resume <run_id>` to inspect the original attempt. Use `status --reconcile` for a read-only inventory. These inspections never start an inference request. A caller-supplied probe for an external write cannot authorize a new model call.

- `PREPARED` records intent before dispatch. The original run can claim it once. `DISPATCHED`, `UNKNOWN`, an interrupted local check, or a changed owner require manual reconciliation. Preserve the state directory and worktree. Do not launch a replacement run to resolve uncertainty.
- For a known implementation result, use `gateforge drive <run_id> --until implement` with the original config. GateForge checks the input and output tree before continuing. If commit started, it requires the original commit, parent, tree and attempt trailer. It will not repeat an uncertain commit or test command. A failed check, expired lease, missing original worktree or changed policy blocks progression.
- For a saved review, use the original verify command with fresh observed CI evidence. The reviewer result is reused only for the same candidate and routing. Subsequent validation is still required.
- GateForge serializes direct and driven delivery attempts in the same state root. It cannot deduplicate independent run IDs, provider-internal requests, or unrelated clients.

Before upgrading, stop writers and preserve the complete state directory. First writable open of a version-zero database with runs creates a private, integrity-checked SQLite backup beside it (`*.pre-invocations-*`). Read-only previews do not migrate. Unfinished legacy IMPLEMENT and VERIFY runs require manual reconciliation even when no receipt exists. A pending attempt also leaves a manual WAL guard understood by the preceding release. Never mix executable versions or roll back over newly dispatched work. Only restore a verified pre-upgrade snapshot to a separate directory when there have been no subsequent external effects or unsettled operations. Compare runs and receipts before switching. Keep the original state for reconciliation.

### Dedicated OpenCode Go runtime

**Live Go operations are blocked in this build.** The host has no independently
verified registration and isolation service. Metadata checks, probes and Go
delivery stop with `GO_HOST_CUSTODY_UNAVAILABLE` or an earlier scope error
before opening the native database or running a process. An empty state root,
a new login or a billing file cannot establish custody. No command-line flag,
environment variable or simulated authority can enable it. Other adapters
retain their existing policies.

The configuration below documents the offline protocol and legacy evidence.
Do not provision new credentials to resolve an outstanding attempt.

Put this policy on the Go pool or on the coder or auditor slot in the external models.json. The slot uses a qualified Go model and an explicit effort. A pool and slot cannot disagree, and no fallback pool is allowed.

```json
{
  "subscription_policy": {
    "runtime_id": "editor",
    "account_ref": "<sha256 of OAuth credential identifier>",
    "workspace_ref": "<sha256 of workspace identifier>",
    "max_in_flight": 1,
    "min_remaining_pct": 5
  }
}
```

Go sessions receive a fixed `--title GateForge` before prompt admission. This avoids
automatic title preparation in OpenCode 2.6.7. A title hook result alone takes
effect after the model request hook. Unexpected title requests still stop the
dispatch with `TITLE_REQUEST_DENIED` when the private marker is available. This
diagnostic cannot establish whether an earlier primary request reached the
provider. Keep unknown attempts blocked for reconciliation.

Legacy evidence can include a dedicated, owner-only directory (0700), a
standalone OpenCode 2.6.7 database and billing.json (0600). Keep existing
credentials isolated and never copy a personal login database. The sandbox,
activated plugin catalog, exact variant and quota checks are exercised offline.
Historical billing evidence has the following fields.

- project_id, account_ref and workspace_ref must match the authorized project and account.
- binary_sha256 must pin the approved OpenCode executable bytes.
- checked_at and expires_at are integer Unix seconds spanning at most 24 hours.
- use_balance, allow_paid_fallback and auto_purchase must all be JSON false. Attest only after verifying the settings in the correct Console workspace. This is an operator statement, not a billing receipt.

Use `gateforge doctor --project demo` for a static check. Neither `--runtime`
nor `--probe` can grant permission here. Never repeat an uncertain probe using
a different ID or root.

Local checks use a private environment on both run and drive. macOS additionally enforces read-only project access and denies network access. On other systems only run trusted test commands in an independently isolated environment. The historical Crossproof decide interface requires a separate `--external-authorization` reference. This reference does not enable execution in the current build. The RFC records the reference digest and separate billing scope. Leave the verifier disabled for zero external inference.

## Accounting for one run

Run `gateforge usage RUN_ID` with the same global `--state-root` used for delivery.
It reads one SQLite snapshot. It does not contact a model, open a session, migrate the
database or replay work. The accounting unit is a unique model attempt in this ledger.
Prepared intents have no dispatch. A dispatch can fail before the provider sees it.
A pending or unknown outcome requires reconciliation of the original attempt.
No complete provider history, external verifier calls or historical billing is implied.

OpenCode step finishes are deltas by default. An explicit `usage_kind: "cumulative"`
uses the last nondecreasing value per series. Replayed steps count once. Conflicting
steps, resets, missing counts and mixed modes leave affected values unknown. Execution
identity continues to require the original, ordered, complete assistant messages.
Other adapters can supply final usage snapshots. Only observed categories are reported.
`wall_ms` runs from dispatch through the first result checkpoint, including local work.
For an unknown dispatch, the fixed diagnostic code indicates which evidence
was missing (context, primary request, HTTP hook or process exit). A missing marker
does not prove that no request reached the provider. Older attempts can lack this detail.
The report omits session IDs, workspace and login references, paths, prompts and replies.
Model and invocation references are hashes. Token categories can overlap across providers.
`observed` sums each field only when present for every dispatched attempt, with null for
unknowns. Check attempt status and observed event counts before drawing conclusions.

Optional local files provide independent comparisons. Use
`gateforge usage RUN_ID --rates rates.json --billing receipts.json`.
Keep these private and separate from the Go preflight attestation. Amounts are decimal
strings in USD. Substitute the exact source digest and report references below.

```json
{
  "schema": "rates.v1", "currency": "USD", "unit": "per_million",
  "source_sha256": "<64 lowercase hex digits>",
  "items": {
    "provider/model#high": {"input":"1","output":"2","reasoning":"0","cache_read":"0.1","cache_write":"1"}
  }
}
```

Each price is the additional contribution of that counter per million units for the
exact model and variant. Adjust the source rates for any overlap before use, including
zero when a category is already fully priced. Omit unsupported models. Estimates need
verified identity, all five counters, and a single priced primary group or final snapshot.
The example rates are synthetic. The provider's reported amount stays separate.

```json
{
  "schema": "billing.v1", "currency": "USD", "source": "operator_receipt",
  "run_ref": "<run_ref from usage>",
  "items": {
    "<attempt_ref from usage>": {
      "confirmed": true, "receipt_sha256": "<digest of the distinct receipt line>",
      "subscription_usd": "0.02", "incremental_cash_usd": "0"
    }
  }
}
```

Supply only amounts confirmed for that attempt. Omit any unavailable field. GateForge
validates the reference format, membership and uniqueness within the file. The operator
is responsible for verifying the underlying receipt. Quota window percentages, including
unchanged values, never establish allowance consumption or cash paid.

Use an owner-controlled directory with no group or other write access.
Rates and billing must be owned, stable regular files up to 1 MiB, with no
links, extra fields or duplicate keys. Use 0644 or stricter for public rates
and 0600 or stricter for private billing. Unsupported ownership checks fail
closed. A normal attempt with a confirmed operator receipt can show
`observed.incremental_cash_usd = "0"`. For a probe the same entry appears
only in `attempts[].unverified_operator_amounts.incremental_cash_usd`.
The amount in `observed` stays null. This is not independent proof of payment.

[Offline acceptance index](acceptance.json) lists criteria 1–100 by delivery phase and
unittest ID. Run `python -m unittest discover -s tests -v` from the repository root.
Check skips on the target platform. Live runtime checks, a billable probe, actual
delivery and business acceptance each need separate evidence and authorization.

## Offline inspection and launch guards

Use `gateforge --state-root STATE invocation inspect ATTEMPT` with either a v1
attempt ID or the redacted attempt reference returned by `usage`. Only if you
already have authorized, quiescent evidence, add `--native-snapshot FILE` to
observe the single-session OpenCode 2.6.7 layout. Do not start the client to
collect evidence, duplicate a login database, or force a WAL checkpoint.
This command does not inspect credentials or message text, contact providers,
migrate state, release capacity or enable replay. It never executes an evidence
file. The CLI has no live resolution or migration path.

The JSON `ok` flag describes reading the view. A successful read can still say
`STILL_UNRESOLVED`. The ledger checks compare local facts, including identity
digests, epochs, events and the manual fence. They cannot establish origin,
process termination, remote request status, billing or permission to act. A
historical `probe.claim`, when present, is an optional source hint, never a
grant. The native input is explicitly supplied and its association remains
unverified even when model and variant match. A pending claim, queue, job,
automation or wake is a risk. Absence of such evidence never releases a hold.
No release, proof renewal, new probe or background recovery is scheduled.

Inspection requires local POSIX SQLite snapshots owned by the current user,
trusted parent directories, no path aliases, and private native files (0600).
Use a quiescent view on a supported host. The reader checks file stamps,
reserved lock bytes, table and column allowlists, and rejects nonempty WAL or
rollback journals. It cannot prove there is no concurrent external actor.
Unstable, unsupported or inaccessible files fail closed. Never substitute an
older snapshot to authorize work.

Bound Go checks the original state root and frozen subscription scope before
starting metadata processes. It rechecks during dispatch and blocks native
recovery hazards. The ordinary unbound OpenCode adapter no longer falls back to
the inherited service, home or database. It reports `OPENCODE_ISOLATION_REQUIRED`
when no managed isolation is available. Runner injection is not launch
authority. Other engines retain their selectors. Use only the original
authorized state and config roots. This stage does not implement trusted host
registration, cross-root rollback protection, native recovery control or
revocation after a process has started. It cannot certify safe release.

When a status query includes a probe, the entire result uses a static redacted
view. Ordinary rows in that result say `STATIC_ONLY`. The query does not visit
their worktrees or contact outside services. Scope the query to an unrelated
project for its normal status view. In a state root with unresolved protected
work, unscoped delivery callbacks and external verifiers may also be blocked.
External Crossproof execution is blocked with `CROSSPROOF_ISOLATION_REQUIRED`.
A temporary home alone cannot establish file isolation.

Omit `--project` to select all projects. Empty project names are rejected.
New state directories are private. A group-writable existing directory requires
owner review and is never silently modified. Portable business reads cannot
authorize a protected probe snapshot. A refused fallback preserves the original
slot and switch budget. Reconcile the blocked task before trying again.

The no-write guarantee is for offline inspection. Live admission reads the
current SQLite ledger and can update SQLite shared-memory bookkeeping. A
contradictory history or missing allowance blocks even a different scope when
the application cannot prove separation. Resolve neither case by resetting
state or retrying a previous attempt.

### Preview a historical decision

Run `gateforge --state-root STATE invocation resolve ATTEMPT` on an authorized
static v1 snapshot. It accepts the same attempt references and optional
`--native-snapshot FILE` as inspection. Only a single, consistent, unresolved
synthetic Go High probe can be previewed. Use `--decision` to compare a proposed
`CONFIRMED_NOT_SENT`, `CONFIRMED_TERMINAL` or `TERMINAL_UNATTRIBUTED` against
the optional evidence. A successful preview returns `target_ref`, a review
digest and outstanding gaps. Even a full match stays `STILL_UNRESOLVED`.
The command rejects apply and approval arguments before opening any inputs.

`--evidence FILE` accepts one private regular file (0600, at most 16 KiB).
Supply UTF-8 JSON with schema `probe-evidence.v1`. Use the exact `target_ref`
from the same preview scope as `target`. Origin, session, native scope, provider,
transport, isolation and process evidence are separate 64-digit lowercase hex
references. Use UTC Unix milliseconds for the coverage window, Unix seconds
for observation and expiry, and a positive custody generation. The exact field
names and enums are in [the manifest validator](../src/gateforge/core/resolution.py).
See [the synthetic fixture](../tests/resolution_fixtures.py) for the shape.
Do not supply credentials, free text or evidence bodies. Files cannot grant
trust or establish a payment amount.

Only the disposable test ledger exercises explicit v1 to v2 migration,
independent attestations (up to five minutes), historical approvals (up to
fifteen minutes) and a separate risk acceptance for unattributed requests.
It creates its own temporary database. Sealing preserves the original UNKNOWN
attempt and manual fence. A lost confirmation can only be reconciled against
the same operation. Revocation and conflicts keep the hold. No production
signer, rollback witness, isolation service or capacity release is installed.

### Historical holds and offline capacity tests

For a quiescent test ledger, `invocation inspect`, `status --reconcile`, `resume`
and `usage` retain the original UNKNOWN and show the separate SEALED audit
state. A static report cannot verify a live guarantee. A seal stays outside
the resumable queue and dry-run drive returns no planned phases. Never remove
its manual fence. A pending confirmation, conflict or withdrawal keeps a hold.

The internal rehearsal pairs a new, single-use approval with a separate
zero-payment limit proof issued strictly after sealing. It counts active work
across projects, checks exclusive native custody and records a fixed, simulated
request with one receipt. Only temporary fixtures run this protocol. If the
test worker exits with unmerged SQLite WAL frames, static queries stop.
Explicit recovery on the owned test ledger can reconcile an exact pending
operation. It never resumes a request. No production database can be supplied.

The lab reconstructs the original runtime from independent, contemporaneous
evidence. Revision `c8dd102` used the runtime binding in its run ID. Revision
`769f517` used the grant and included a fixed title in the binding. The two
plugin snapshots under `tests/fixtures` are inert inputs from those revisions.
A missing archive or ambiguous session keeps the hold. A single matching
request still requires independent evidence of the outcome and coverage.

Only v1 supports an explicit native snapshot for inspection. The v2 test ledger
rejects arbitrary native paths, including for sibling attempts. After a
`SEALED_NATIVE` disposition the lab can consult only a current, redacted view
from the same custodian. The witness keeps a non-decreasing time floor even
during revocation. All approval and limit serials share one namespace.

`HTTP_READY` records preparation. Only independent evidence of a closed
controller can record `NOT_HANDED_OFF`. An uncertain handoff or missing
response leaves the attempt held as `UNKNOWN`. If the witness is unreachable,
local negative evidence remains unconfirmed. Never retry a transport or
clear an unmatched reservation to repair the audit.

For a changed credential, the simulation must independently map both
credential references to the same provider principal and workspace at each
handoff. The redacted view is pinned to its original interval. Renewal is
unsupported and expiry blocks further actions. A pending transport audit
retains `transport_outcome=UNKNOWN` across confirmation recovery until a
verified receipt arrives within the original uninterrupted execution.

## Development build compatibility

Use `gateforge init --original-route --project demo` to select Orca coordination, Go coding and Codex review for new configurations. Detection also recommends this layout when all three clients are present. Existing selections stay intact. No agent is launched for coordination. A bundled template contains no account binding.

- Project doctor reports six tier/risk cases. The dry-run field `delivery_readiness` reports static blockers and unchecked roles. Neither grants permission. The npm Codex 0.180.0 completion event lacks the required response identity.
- Local RFC skeletons start as drafts. After explicit acceptance use `promote <rfc_id> --approve-draft --project demo --repo <repo-id>`. Pass one task object or a single-item array with `run --project demo --repo <repo-key> --contract <file> --dry-run`. The repository key refers to its entry in the profile. Do not supply a second goal, tier, risk or task kind. The contract grants no execution, spending or release authority.
- Matching Crossproof requirements are mandatory by default. Only an explicitly advisory policy uses `required: false`. External execution remains disabled. A review must return exactly one findings object without adjudication fields. The verify result separates `passed` from command processing. Manual findings cannot authorize release.
- Go checks look for an active all-spend, per-member zero-dollar budget. Coding and review require an explicit integer `max_model_requests` from 1 to 128. These checks do not establish actual settlement, host custody or historical resolution. Do not change old approvals, accounts or roots to bypass an unresolved attempt.
- Remote readers must supply the approved revision, base revision, required check names, expected apps and completed check evidence. Deployment receipts bind smoke results to the merged revision. Missing trusted callbacks stop automation.
