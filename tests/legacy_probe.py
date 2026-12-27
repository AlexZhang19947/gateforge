"""Seed pre-guard history and inconsistent old files for offline regression tests."""
from gateforge.core.store import ControlPlaneStore


class LegacyStore(ControlPlaneStore):
    def _guard_writes(self, db, run_id):
        pass
