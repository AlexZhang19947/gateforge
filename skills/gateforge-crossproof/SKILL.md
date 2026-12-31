---
name: gateforge-crossproof
description: Coordinate Pre-dev and Post-dev loose coupling between Crossproof (.trace/ artifacts) and GateForge passive local handoffs using scripts/crossproof_bridge.py without modifying src/gateforge/.
---

# GateForge + Crossproof Loose-Coupling Workflow

Combine **Crossproof** empirical/adversarial verification (`.trace/` flight recorder) with **GateForge** passive local coordination (`plan`, `register`, `receive`, `assess`, `rework`, `revoke`) using the standalone stdlib bridge [`scripts/crossproof_bridge.py`](../../scripts/crossproof_bridge.py).

- **Zero invasion**: `src/gateforge/` is untouched; zero third-party runtime dependencies (Python >= 3.10 stdlib only).
- **Separate state**: Keep Crossproof `.trace/` in the working repo/artifact tree and GateForge's ledger in a dedicated private `--state-root` outside the repository.
- **Fail-closed authority**: The bridge produces envelopes and proof bundles only; it never runs `gateforge receive --attest`, never fabricates reviewer identity (`instance`, `session`, `turn`, or `actual_model`), and never auto-passes `manual` human gates or `waiver` receipts.

---

## Pre-dev: Crossproof `guard` / `decide` -> GateForge `plan` / `register`

1. **Surface known dead ends** before proposing work:
   ```sh
   crossproof guard check
   ```
2. **Run empirical decision & obligation screening**:
   ```sh
   crossproof decide "<problem statement>" --out docs/DECISION_MEMO.md
   ```
3. **Author the GateForge contract (`task.json`)** encoding approved scope and acceptance criteria (`artifact` or `scope`, automated `check` criteria, optional `review`, and `manual` human closeout).
4. **Dry-run and explicitly register the contract**:
   ```sh
   gateforge --state-root /path/to/private-state plan --contract task.json --workspace /path/to/repo
   # Inspect the entire proposal and copy its contract digest into CONTRACT:
   gateforge --state-root /path/to/private-state register --contract task.json --workspace /path/to/repo --approve <CONTRACT>
   ```
5. *(Optional, report tasks)* Bridge a `decide` or `ask` trace into an M2 `artifact` delivery envelope + verified report artifact:
   ```sh
   python3 scripts/crossproof_bridge.py \
     --trace .trace/<decide_or_ask_run_id> \
     --contract <CONTRACT> \
     --actor writer \
     --out-envelope /tmp/delivery.json \
     --out-artifact /tmp/decision_memo.md
   ```

---

## Post-dev: Crossproof `xray` / `gate` / `guard` / `challenge` -> Bridge -> GateForge `receive` / `assess`

1. **Deliver the candidate commit or patch to GateForge** (and after independent check, `--attest <REF>` to obtain `<CANDIDATE>`, `<BASE>`, `<HEAD>`, `<MATERIAL>`):
   ```sh
   gateforge --state-root /path/to/private-state receive <task_id> --input delivery.json [--artifact patch.diff] --workspace /path/to/repo
   gateforge --state-root /path/to/private-state receive <task_id> --input delivery.json [--artifact patch.diff] --workspace /path/to/repo --attest <REF>
   ```
2. **Run Crossproof post-dev verification**:
   ```sh
   crossproof xray results/rows.csv --invariant "..."
   crossproof gate loop H_1 V_1 ...
   crossproof guard check --files src/target.py --run-regressions
   crossproof challenge --files src/target.py
   ```
3. **Bridge `.trace/<run_id>/` into GateForge M2 `check` envelopes** (`xray`, `gate`, `gate_loop`, `guard`, or `challenge` mapped to a `check` criterion):
   ```sh
   python3 scripts/crossproof_bridge.py \
     --trace .trace/<xray_or_gate_run_id> \
     --contract <CONTRACT> \
     --actor verifier \
     --type check \
     --candidate <CANDIDATE> \
     --criterion C_XRAY \
     --base <BASE> \
     --head <HEAD> \
     --out-envelope /tmp/xray_env.json \
     --out-proof /tmp/xray_proof.json
   ```
4. **Bridge `challenge` into an M2 `review` envelope (unsigned reference by default)**:
   ```sh
   python3 scripts/crossproof_bridge.py \
     --trace .trace/<challenge_run_id> \
     --contract <CONTRACT> \
     --actor reviewer \
     --type review \
     --candidate <CANDIDATE> \
     --criterion C_REVIEW \
     --material <MATERIAL> \
     --out-envelope /tmp/review_env.json \
     --out-proof /tmp/review_proof.json
   ```
   - Without `--instance`, `--session`, `--turn`, `--confirm-read-only`, and `--confirm-isolated`, the envelope emits `instance=session=turn=null` and `read_only=isolated=false` (`unsigned_reference_only: true`).
   - GateForge records it as an **unsigned reference** only; `receive --attest` rejects it unless the operator independently confirms native identity, verifiable `actual_model` on every challenger vote, read-only execution (with zero `workspace_drift_observed`), and workspace isolation.
5. **Feed into GateForge passive handoffs and assess**:
   ```sh
   # Step A: Record reference (no --attest yet)
   gateforge --state-root /path/to/private-state receive <task_id> --input /tmp/xray_env.json --artifact /tmp/xray_proof.json --workspace /path/to/repo

   # Step B: After operator verifies provenance and contents, attest eligible receipts
   gateforge --state-root /path/to/private-state receive <task_id> --input /tmp/xray_env.json --artifact /tmp/xray_proof.json --workspace /path/to/repo --attest <REF>

   # Step C: Assess current state and remaining obligations
   gateforge --state-root /path/to/private-state assess <task_id>
   ```
6. **Handle blockers and final human closeout**:
   - If an attested blocking review leaves `state="changes_requested"`, authorize rework with `gateforge --state-root /path/to/private-state rework <task_id> --approve <REVIEW_DIGEST>`.
   - Final `manual` human acceptance receipts are **always** authored and attested directly by the human operator (`scripts/crossproof_bridge.py` explicitly refuses `--type manual` and `--type waiver`).

---

## Fail-Closed Guarantees

1. **Trace integrity**: Directory traces require valid `manifest.json`, unbroken `events.jsonl` SHA-256 hash chain, exact `last_seq`/`log_sha256` match, and verified referenced CAS blobs. Detached `manifest.json` files without `events.jsonl` are rejected.
2. **Strict passing allowlist**: Only verified passing outcomes map to `result="pass"` (`xray`: `SUPPORTED`; `gate`/`gate_loop`: `VERIFIED`; `guard`: `CLEAN`/`RESOLVE_PASSED`; `challenge`: `UPHELD` + `ok=true` + no surface test failures; `decide`: unconditional `VERIFIED`/`ADOPT`). Aborted, degraded, `MEASURED` (zero invariants), `ADVISORY_MATCH`, `QUARANTINED`, `FALSIFIED`, `REFUTED`, `UNRESOLVED`, or missing-status runs map to `result="fail"`.
3. **No fabricated reviewer identity**: Partial `--instance`/`--session`/`--turn` is rejected; binding native review identity onto an unverified standalone JSON summary or a `challenge` trace with missing/`"unreported"` `actual_model` is refused; `--confirm-read-only` is refused if `workspace_drift_observed` occurred.
4. **Human gates stay human**: `--type manual` and `--type waiver` always fail closed.
