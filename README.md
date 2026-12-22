# forge-harness

A business-agnostic, zero-runtime-dependency (Python >=3.10 standard library) multi-model software delivery orchestration harness.

## Core Design Principles

- **Headless CLI First + Optional Enhanced Host**: Runs anywhere (terminal, IDE, CI) with zero external runtime dependencies; optionally integrates with desktop agent hosts.
- **SQLite Single-Transaction Control Plane**: All run state, orthogonal `Phase x Status`, external side-effect WAL (`PLANNED -> INTENT_RECORDED -> DISPATCHED -> CONFIRMED | UNKNOWN -> RECONCILE -> terminal`), short-lease ordered locks, `owner_epoch` fencing, and operation receipts live in one SQLite database.
- **Redacted Content-Addressed Storage (CAS)**: All persisted command outputs and evidence pass through `Redactor` before touching disk.
- **3 Versioned Core Contracts**:
  - `task_contract.v1`
  - `execution_handoff.v1` (strictly separates `control_plane_facts` from `executor_claims`)
  - `verification_verdict.v1`
- **Unified Candidate Identity**: Reviews, CI, approvals, deployments, and verifications bind to `candidate_id` (`base_sha` + `head_sha` + `merge_tree_sha` + `canonical_diff_sha256`).
- **Explicit Closeout Separation**: `confirm-done`, `archive`, and `cleanup` are separate explicit actions with safety preconditions.

## Quick Start

```bash
pip install -e .
forge init --project my-app
forge doctor --project my-app
forge run --project my-app --goal "Fix edge-case validation" --dry-run
```

## Running Tests

Core tests run with Python's built-in `unittest` (no third-party packages required):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
