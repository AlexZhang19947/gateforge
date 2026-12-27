"""Keep the offline evidence index resolvable under unittest discovery."""
import json
from pathlib import Path
import unittest


class AcceptanceRegistry(unittest.TestCase):
    def test_ac100_all_criteria_have_runnable_evidence(self):
        path = Path(__file__).resolve().parents[1] / "docs" / "acceptance.json"
        cases = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([case["id"] for case in cases], list(range(1, 101)))
        loader = unittest.TestLoader()
        for case in cases:
            with self.subTest(criterion=case["id"]):
                self.assertIn(case["pr"], (1, 2, 3, 4))
                self.assertTrue(case["tests"])
                for name in case["tests"]:
                    suite = loader.loadTestsFromName(name)
                    self.assertFalse(loader.errors)
                    self.assertEqual([test.id() for test in suite], [name])
                    if case["id"] != 100:
                        self.assertNotEqual(name, self.id())
