import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_flow.manager import intake
from agent_flow.optimizer import Comparison, optimize
from agent_flow.records import Records
from agent_flow.schema import ValidationError


class OptimizerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.records = Records(self.root / "records.sqlite")
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def test_disabled_and_pre_run_replay(self):
        calls = self.root / "calls"

        def evaluator(variant, measures):
            with calls.open("a") as log:
                log.write(variant + "\n")
            return {name: 20 if variant == "before" else 10 for name in measures}

        def run(comparison):
            return optimize(self.records, comparison, evaluator, run_id="run", now=self.now,
                            inputs={"same": "input"})

        self.assertEqual(run(Comparison("test", "before", "after", ("duration",))), ())
        self.assertFalse(calls.exists())
        comparison = Comparison("test", "before", "after", ("duration",), pre_run=True)
        before, after = run(comparison)
        self.assertEqual(run(comparison), (before, after))
        self.assertEqual(calls.read_text().splitlines(), ["before", "after"])
        self.assertEqual(self.records.get(after)["outcomes"], {"duration": 10})

    def test_cadence_window_and_timeout(self):
        def slow(variant, _):
            if variant == "slow":
                time.sleep(10)
            return {"duration": 1}
        comparison = Comparison("cadence", "slow", "fast", ("duration",),
                                timeout_seconds=0.04, cadence_seconds=60)
        def run(now):
            return optimize(self.records, comparison, slow, run_id="another", now=now)
        first = run(self.now)
        self.assertEqual(run(self.now + timedelta(seconds=10)), first)
        self.assertNotEqual(run(self.now + timedelta(seconds=60)), first)
        self.assertEqual(self.records.get(first[0])["evidence"], "evaluation timed out")
        self.assertEqual(self.records.get(first[1])["status"], "passed")

    def test_goal_intake_requires_acceptance_and_maps_both_sources(self):
        self.assertEqual(intake("local notes", goal_id="notes", acceptance_criteria=("checks",)).source,
                         "unstructured")
        self.assertEqual(intake({"goal_id": "spec", "objective": "deliver",
                                 "acceptance_criteria": ["checks"], "tradeoff": "cheap"}).tradeoff, "cheap")
        with self.assertRaises(ValidationError):
            intake("ambiguous", goal_id="missing")
