"""Accounting uses synthetic replies, immutable attempts and no network."""
from __future__ import annotations

import copy
import json
import unittest

from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
import io
from pathlib import Path
import tempfile
from unittest.mock import patch

from gateforge.cli import main
from gateforge.core.metering import FIELDS, stream_meter, tokens, dollars
from gateforge.core.model_invocation import Attempt, digest
from gateforge.core.store import ControlPlaneStore
from gateforge.ops.drive import drive_run_pipeline
from gateforge.ops.usage import usage_report
from test_batch3_drive_and_crossproof import _setup_workspace, _StubCoderAdapter, _seed_scout_run
from test_invocation_recovery import LostProcess
from test_execution_identity import history, replay, check


def sample():
    stream, page = history()
    for step, count in zip((stream[2], stream[5]), (40, 60)):
        step["part"]["tokens"] = {"input": count, "output": 10, "reasoning": 3,
                                  "cache": {"read": 7, "write": 4}}
        step["part"]["cost"] = 0.012
    return stream, page


class TestMeter(unittest.TestCase):
    def test_ac52_incremental_steps(self):
        result, _ = replay(*sample())
        self.assertEqual(result.usage["input"], 100)
        self.assertEqual(result.usage["cache_read"], 14)
        self.assertEqual(result.usage["cache_write"], 8)
        self.assertEqual(result.usage["output"], 20)
        self.assertEqual(result.usage["reasoning"], 6)

    def test_ac53_replay_counted_once_identity_still_strict(self):
        stream, page = sample()
        stream.append(copy.deepcopy(stream[-1]))
        result, _ = replay(stream, page)
        self.assertFalse(check(result)["verified"])
        self.assertEqual(result.usage["input"], 100)

    def test_ac54_cumulative(self):
        stream, page = sample()
        for event in (stream[2], stream[5]):
            event["part"]["usage_kind"] = "cumulative"
        result, _ = replay(stream, page)
        self.assertEqual(result.usage["input"], 60)
        self.assertEqual(result.usage["output"], 10)

    def test_replayed_zero_needs_native_cost(self):
        stream, page = sample()
        stream[2]["part"]["cost"] = 0
        result, _ = replay(stream, page)
        self.assertNotIn("provider_usd", result.meter)
        page["data"][0]["cost"] = 0
        result, _ = replay(stream, page)
        self.assertEqual(result.meter["provider_usd"], "0.012")

    def test_conflict_reset_and_auxiliary(self):
        stream, _ = sample()
        def measure():
            return stream_meter("\n".join(map(json.dumps, stream)))

        stream[-1]["part"]["kind"] = "title"
        self.assertEqual(measure()["groups"]["title"]["input"], 60)
        stream[-1]["part"].pop("kind")
        for i in (2, 5):
            stream[i]["part"]["usage_kind"] = "cumulative"
        stream[-1]["part"]["tokens"]["input"] = 1
        self.assertNotIn("input", measure())
        stream.append(copy.deepcopy(stream[-1]))
        stream[-1]["part"]["cost"] = 0
        self.assertEqual(measure(), {"status": "CONFLICT"})

    def test_unknown_fields_do_not_become_zero_or_infinity(self):
        self.assertEqual(tokens({"input": True, "output": -1, "cache_read": 0, "reasoning": 0.4}),
                         {"cache_read": 0})
        self.assertFalse(tokens({"input": 5, "input_tokens": 7}))
        for amount in (True, -1, "1e100000", "0e100000", "NaN", "Infinity", {}):
            self.assertIsNone(dollars(amount))


class Metered(_StubCoderAdapter):
    def invoke(self, **kwargs):
        stream, _ = sample()
        meter = stream_meter("\n".join(map(json.dumps, stream)))
        meter["secret"] = "PRIVATE_MARKER"
        return replace(super().invoke(**kwargs), meter=meter, session_id="PRIVATE_MARKER",
                       observed_events={"retry": 1, "PRIVATE_MARKER": 88})


class TestReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        _, self.cfg, self.state, models, profile = _setup_workspace(self.root)
        self.rid = "PRIVATE_MARKER"
        _seed_scout_run(state_root=self.state, models_cfg=models, profile=profile, run_id=self.rid)
        self.store = ControlPlaneStore(self.state / "state.db")
        self.coder = Metered()

    def drive(self):
        return drive_run_pipeline(run_id=self.rid, config_root=self.cfg, state_root=self.state,
                                  until="implement", coder_adapter_override=self.coder)

    def report(self, **options):
        return usage_report(self.state, self.rid, **options)

    def mutate(self, fn):
        with self.store.transaction() as conn:
            row = conn.execute("SELECT checkpoint FROM model_invocations").fetchone()
            data = json.loads(row[0])
            fn(data["verification"])
            conn.execute("UPDATE model_invocations SET checkpoint=?", (json.dumps(data),))

    def test_ac55_unknown_cost(self):
        self.assertTrue(self.drive()["ok"])
        self.mutate(lambda proof: proof["meter"].pop("provider_usd"))
        amounts = self.report()["observed"]
        for key in ("reference_usd", "provider_usd", "incremental_cash_usd", "subscription_usd"):
            self.assertIsNone(amounts[key])
        self.assertEqual(amounts["tokens"]["input"], 100)

    def test_ac56_unchanged_quota_is_not_zero(self):
        self.assertTrue(self.drive()["ok"])
        window = {"weekly": 57, "rolling": 0, "monthly": 8}
        self.mutate(lambda proof: proof.update(runtime={"before_pct": window, "used_pct": window}))
        item, = self.report()["attempts"]
        self.assertEqual(item["quota_used_pct"], {"before": window, "after": window})
        self.assertIsNone(item["subscription_usd"])
        self.assertIsNone(item["incremental_cash_usd"])

    def test_ac57_no_duplicate_after_resume(self):
        with patch("gateforge.ops.drive._collect_git_facts", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        before = self.report()
        self.assertEqual(before["dispatched"], 1)
        self.assertEqual(before["observed"]["tokens"]["input"], 100)
        self.assertTrue(self.drive()["ok"])
        after = self.report()
        self.assertEqual(self.coder.calls, 1)
        self.assertEqual(after["observed"], before["observed"])
        item, = after["attempts"]
        self.assertEqual(item["state"], "APPLIED")
        self.assertGreaterEqual(item["wall_ms"], 0)
        self.assertEqual(item["events"], {"retry": 1})

    def test_ac58_redacted_cli(self):
        self.assertTrue(self.drive()["ok"])
        self.mutate(lambda proof: proof.update(runtime={"used_pct":{"weekly":"PRIVATE_MARKER"}},
                                               declared_model="PRIVATE_MARKER", requested_variant="PRIVATE_MARKER"))
        for args, expected in [([], 0), (["--rates", str(self.root / "PRIVATE_MARKER")], 1)]:
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(output):
                code = main(["--state-root", str(self.state), "usage", self.rid, *args])
            self.assertEqual(code, expected)
            self.assertNotIn("PRIVATE_MARKER", output.getvalue())
            self.assertNotIn(str(self.root), output.getvalue())
            self.assertEqual(json.loads(output.getvalue())["ok"], expected == 0)

    def test_ac87_independent_amounts_and_receipt_binding(self):
        self.assertTrue(self.drive()["ok"])
        prices, billing = self.root / "prices", self.root / "billing"
        prices.write_text(json.dumps({"schema":"rates.v1", "currency":"USD", "source_sha256":"b"*64,
                                      "unit":"per_million", "items":{"gpt-coder#high":dict.fromkeys(FIELDS, "1")}}))
        attempt, = self.report()["attempts"]
        receipt = {"confirmed":True, "incremental_cash_usd":"0", "subscription_usd":"0.02", "receipt_sha256":"d"*64}
        doc = {"schema":"billing.v1", "currency":"USD", "run_ref":digest(self.rid),
               "source":"operator_receipt", "items":{attempt["attempt_ref"]:receipt}}
        billing.write_text(json.dumps(doc))
        amounts = self.report(rates=prices, billing=billing)["observed"]
        self.assertEqual(amounts["reference_usd"], "0.000148")
        self.assertEqual(amounts["provider_usd"], "0.024")
        self.assertEqual(amounts["subscription_usd"], "0.02")
        self.assertEqual(amounts["incremental_cash_usd"], "0")
        self.assertIsNone(self.report()["observed"]["incremental_cash_usd"])
        for invalid in (dict(doc, run_ref=digest("other")), dict(doc, items={"other":receipt}),
                        dict(doc, items={attempt["attempt_ref"]:dict(receipt, confirmed=False)})):
            billing.write_text(json.dumps(invalid))
            self.assertFalse(self.report(billing=billing)["ok"])

    def test_unknown_dispatch_and_missing_database(self):
        missing = self.root / "absent"
        self.assertFalse(usage_report(missing, self.rid)["ok"])
        self.assertFalse(missing.exists())
        with patch.object(self.coder, "invoke", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        report = self.report()
        self.assertEqual(report["attempts"][0]["action"], "MANUAL_REQUIRED")
        self.assertIsNone(report["observed"]["tokens"]["input"])

    def test_prepared_not_counted(self):
        with patch.object(Attempt, "dispatch", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        self.assertEqual(self.report()["dispatched"], 0)
        self.assertIsNone(self.report()["observed"]["provider_usd"])
