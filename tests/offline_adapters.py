"""Test-only boundary for previous synthetic, unbound OpenCode replies."""
from unittest.mock import patch


def allow_recorded_opencode(case):
    from gateforge.ops.orchestrator import _unbound_adapter

    def recorded(slot, override):
        if override is not None and slot.get("adapter") == "opencode_cli":
            return override
        return _unbound_adapter(slot, override)

    # Synthetic recorded replies still exercise the downstream identity checks.
    from gateforge.routing.readiness import require_roles
    def recorded_roles(route, *, rehearsal=False, roles=("slot:coder", "slot:auditor")):
        selected = tuple(k for k in roles if not (rehearsal and
                         route["frozen_slots"].get(k, {}).get("adapter") == "opencode_cli"))
        return require_roles(route, rehearsal=rehearsal, roles=selected)
    roles_patch = patch("gateforge.routing.readiness.require_roles", recorded_roles)
    roles_patch.start()
    case.addCleanup(roles_patch.stop)
    custody = patch("gateforge.adapters.go_runtime.require_host_custody", return_value=None)
    custody.start()
    case.addCleanup(custody.stop)
    selector = patch("gateforge.ops.orchestrator._unbound_adapter", side_effect=recorded)
    selector.start()
    case.addCleanup(selector.stop)


def replay_recording(adapter, recorded, *, prompt, cwd, model, effort):
    from gateforge.adapters.process_utils import call_runner
    steps = adapter.protocol(prompt=prompt, model=model, effort=effort)
    cmd, timeout = next(steps)
    while True:
        reply = call_runner(recorded, cmd, cwd=cwd, timeout_seconds=timeout)
        try:
            cmd, timeout = steps.send(reply)
        except StopIteration as done:
            return done.value


def bind_trace_fixture(directory, state_root, run_id):
    import json
    from gateforge.core.model_invocation import digest
    from gateforge.core.store import ControlPlaneStore
    store = ControlPlaneStore(state_root / "state.db")
    candidate = store.get_contracts(run_id, "execution_handoff.v1")[-1]["candidate"]
    path = directory / "manifest.json"
    doc = json.loads(path.read_text())
    doc.update(kind="verify", log_sha256="b" * 64,
               gateforge={"stage": "VERIFY", "run_id": run_id, "candidate_id": candidate["candidate_id"],
                          "input_digest": digest(candidate)})
    path.write_text(json.dumps(doc))


def allow_recorded_crossproof(case):
    """Only tests may supply an in-memory reply. Never start an executable."""
    def recorded(runner):
        if runner is None:
            from gateforge.adapters.crossproof import CrossproofUnavailableError
            raise CrossproofUnavailableError("CROSSPROOF_ISOLATION_REQUIRED")
        return runner

    stub = patch("gateforge.adapters.crossproof._transport", side_effect=recorded)
    stub.start()
    case.addCleanup(stub.stop)
