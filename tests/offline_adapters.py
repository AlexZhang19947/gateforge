"""Test-only boundary for previous synthetic, unbound OpenCode replies."""
from unittest.mock import patch


def allow_recorded_opencode(case):
    from gateforge.ops.orchestrator import _unbound_adapter

    def recorded(slot, override):
        if override is not None and slot.get("adapter") == "opencode_cli":
            return override
        return _unbound_adapter(slot, override)

    selector = patch("gateforge.ops.orchestrator._unbound_adapter", side_effect=recorded)
    selector.start()
    case.addCleanup(selector.stop)
