# Contributing to GateForge

Thank you for your interest in contributing to GateForge!

## Core Engineering Rules

1. **Zero third-party runtime dependencies in core**: `src/gateforge/` must run on Python >=3.10 standard library only.
2. **No private paths, org literals, or secrets**: `tests/test_repo_hygiene.py` runs in CI and fails on any secret-like literal or hardcoded private identifier.
3. **Deterministic & testable**: Every new state transition, guardrail, or adapter must include hermetic offline tests (zero external network/API cost).

## Local Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
