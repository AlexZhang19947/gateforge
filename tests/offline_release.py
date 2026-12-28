"""Test-only substitute for native origin. Keep all journal and candidate checks."""
from unittest.mock import patch


def enable_rehearsal(case):
    def synthetic_only(record):
        case.assertEqual(record["origin"], "rehearsal")
    stub = patch("gateforge.ops.execution._require_native", synthetic_only)
    stub.start()
    case.addCleanup(stub.stop)
