# Passive local handoffs

Use this workflow to coordinate work done independently by a person or an agent.
It never starts a client, runs tests, contacts a service, writes to a checkout or
creates an external approval. The operator must own a new, private directory outside
the project. Use a trusted machine, CLI installation, executable search path and
local Git configuration. Keep the ledger and operator terminal inaccessible to
participants. A digest identifies content. Anyone who can run these commands as
the operator can approve it. This is a local trust boundary, with no identity
service, platform verification or cross-directory mutual exclusion.

## Report without Git or agent software

Save this proposal as `task.json`.

```json
{"task":"notes","revision":1,"project":"sample","goal":"Document compatibility",
 "kind":"report","endpoint":"report","author":"writer",
 "criteria":[{"id":"A","standard":"Report covers versions and scope","source":"artifact"},
             {"id":"B","standard":"Confirm sources and gaps","source":"manual","by":"owner"}]}
```

Run `gateforge plan --contract task.json`. Check the **entire proposal**. If approved,
use its contract digest in place of CONTRACT below. Use a different directory
from legacy GateForge. A first registration creates a private directory if missing.

```sh
gateforge --state-root ./private register --contract task.json --approve CONTRACT
```

Save a receipt as `delivery.json`, replacing CONTRACT. For a purely human report
without native session metadata, set instance, session and turn to JSON null.

```json
{"id":"delivery","contract":"CONTRACT","round":1,"actor":"writer",
 "instance":null,"session":null,"turn":null,"type":"artifact"}
```

```sh
gateforge --state-root ./private receive notes --input delivery.json --artifact report.txt
```

This stores only a reference. Check the original, authorship, scope, version and
acceptance standard independently. Never copy approvals from the submitter.
After verification repeat that command with `--attest REFERENCE`, using the
returned reference digest. A changed file needs fresh verification. Evidence A
now counts. For B use a separate receipt and the owner's proof file with the
same two steps. Construct the proof as described in [Evidence bundles](#evidence-bundles). Replace CANDIDATE with the accepted candidate digest, and PROOF
with the SHA-256 of the exact proof bytes.

```json
{"id":"confirmation","contract":"CONTRACT","round":1,"actor":"owner",
 "instance":null,"session":null,"turn":null,"type":"manual",
 "criterion":"B","candidate":"CANDIDATE","proof":"PROOF","result":"pass"}
```

`gateforge --state-root ./private assess notes` and `status --task notes` show the
same stored decision. A completed report grants no further rights. Keep original
files separately. Only sanitized metadata belongs in receipts. No raw report,
patch, proof or checkout path is stored. Envelopes are UTF-8 JSON up to 256 KiB.
Artifacts and proofs must be regular files up to 8 MiB.

## Code and review

- Set kind to `commit` or `patch`, with the same endpoint or `review`. Include a
  criterion with source `scope` and a top-level scope object, for example
  `{"repo":"lib","branch":"work","base":"FULL_COMMIT_ID","allow":["src/"],"deny":["src/private/"],"required":["src/main.py"],"expected":["src/"]}`.
  Paths are exact or directory prefixes ending in a slash. Every required rule
  and at least one nonempty expected rule must match the final change. Denials
  also apply to intermediate commits. Use a stable clean checkout and pass the same
  canonical absolute `--workspace` to plan, register and receive. Plan identifies
  the directory without running Git. Registration approves that identity and base.
- Commit delivery omits `--artifact`. Git must show a clean, linear chain of up to
  256 commits from the approved baseline. Patch delivery takes a text Git diff
  against the clean baseline as the artifact. Only simple regular-file edits are
  supported. A patch never becomes a commit. Git observations assume a trusted,
  stationary local repository without helpers, partial clones or hidden index
  entries. They cannot attest historical access or enforce a sandbox.
- Use the manual receipt shape for other evidence, changing type, criterion and
  actor to the approved source, ID and independent `by`. A check adds `check_id`,
  positive `attempt`, `base` and `head` (patch digest for a patch, "none" and report
  digest for a report). Confirm the authoritative final attempt and provider.
  A task with `bugfix:true` requires a repro criterion. A repro adds base, head,
  SHA-256 digests `method` (one method and inputs), `red` and `green` (distinct
  logs), and integer `base_exit` and `head_exit`. Only 1 then 0 can pass.
  Independently verify those references against the proof before attesting.
  A repro criterion may name `waiver_by`. Only that actor can supply a
  `waiver` receipt with a reason instead of a result. Waived items count separately.
- For endpoint review, require one review criterion. Both implementation and
  review need actual instance, session and turn IDs. The review adds the
  candidate's `material` digest, `covered` paths for the entire chain,
  `read_only`, `isolated`, `issues` (ID to description), and `resolved`
  (previous ID to resolution evidence digest). Do not attest without independent
  confirmation of distinct identity, memory, read-only tools, workspace isolation,
  complete materials, findings and final outcome. These declarations alone cannot
  pass. Advice may stay a reference. Use `fail` for open blockers. Note that
  enforced read-only sandboxing (for example `codex exec --ephemeral --json -s read-only`)
  is separate from verifiable M2 review sign-off identity: if a native CLI omits
  `actual_model` or `turn_id` (as in `codex-cli 0.180.0`), or cannot resume the
  original read-only session across rework rounds, keep that output as an unsigned
  reference only and never fabricate `turn` or attest from requested model flags,
  exit code `0`, or assistant `"PASS"` prose.
- To approve returning the issues to the original author use
  `rework TASK --approve REVIEW_DIGEST`. It only prints instructions. Use the
  original sessions, increment round and supply a new candidate. Prior checks
  and reviews lose effect. Re-review must account for every prior blocker.
  Receipts are unique per revision. Use a fresh turn for each new observation.
- `revoke TASK --approve CONTRACT` stops further acceptance. For changed
  requirements or conflicting final outcomes, approve the next revision with
  `register --previous OLD_CONTRACT --approve NEW_CONTRACT ...`.
  Required checks persist. Earlier evidence does not count for the new revision.
  Status describes the recorded candidate, never live checkout freshness.
- The same passive projection is available with `status --task TASK`. Legacy tasks
  stay on their original protocol. Never migrate or resume an in-flight task by
  importing it into this ledger.

## Evidence bundles

For all non-artifact receipts use a JSON proof file with exactly two properties.
`receipt` is a copy of the envelope without `proof`. `evidence` has the form
described below. Hash the exact file bytes with SHA-256 and set `proof` in
the envelope. GateForge reads the proof but persists only the approved
metadata. Sanitize inputs before sharing.

* For manual, check and waiver receipts, evidence is nonempty text from the independent source.
* For repro, evidence contains three nonempty strings `method`, `red`, `green`.
  Include the method and inputs, the baseline log and the candidate log,
  respectively. The receipt contains the canonical JSON digest of each string.
* For review, evidence contains nonempty text `observations` and a
  `resolutions` object keyed by resolved issue ID. Use an empty object for
  the first review. Each resolution contains `review` (the prior blocking
  receipt digest from `handoff.blocking_receipt`), `candidate` (the new candidate
  digest), and `observation` (what the reviewer verified). Set each value
  in the receipt's `resolved` map to the canonical JSON digest of that object.
  The separate top-level `review` used to approve rework covers the entire
  decision history. Recheck it after new evidence arrives. Resolve open
  blockers before registering a new revision. If an approval was revoked with open
  issues, explicitly reauthorize them on the next registration using
  `--carry-review` and the revoked decision's `carry_review` digest. The original
  author session must supply a different artifact and the same reviewer must
  still address each inherited issue. Previous passes do not transfer.

Canonical JSON digests use
`hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()`.
GateForge checks the bindings and outcome consistency. Only the operator can
verify the actual contents and provenance. A later failure on a higher check
attempt invalidates the earlier success. Conflicting observations at the same
attempt block completion. An exact replay after subsequent changes returns
current status and the original accepted projection under `original_receipt`.

## Optional Crossproof bridge

To couple Crossproof `.trace/` outputs with passive local handoffs without
modifying `src/gateforge/`, use the standalone stdlib bridge
[`scripts/crossproof_bridge.py`](../scripts/crossproof_bridge.py) and follow
[`skills/gateforge-crossproof/SKILL.md`](../skills/gateforge-crossproof/SKILL.md).
The bridge verifies `.trace/<run_id>/` hash chains read-only and emits valid M2
`artifact`, `check`, or `review` envelopes plus exact proof bundles while failing
closed on missing/tampered fields, unverified reviewer `actual_model` or native
`instance`/`session`/`turn` identity (defaulting `review` to an unsigned
reference), and refusing to auto-generate `manual` or `waiver` human gates.
