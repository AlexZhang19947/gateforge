"""Test-only boundary for previous synthetic, unbound OpenCode replies."""
from unittest.mock import patch


def allow_recorded_opencode(case):
    from gateforge.ops.orchestrator import _unbound_adapter

    def recorded(slot, override):
        if override is not None and slot.get("adapter") == "opencode_cli":
            return override
        return _unbound_adapter(slot, override)

    # Synthetic recorded replies still exercise the downstream identity checks.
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
