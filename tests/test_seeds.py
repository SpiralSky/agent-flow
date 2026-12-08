import unittest
from dataclasses import replace

from agent_flow import seeds
from agent_flow.schema import TaskUnit


class SeedTests(unittest.TestCase):
    def test_day_one_baseline(self):
        self.assertEqual((seeds.PLANNER_MODEL, seeds.PLANNER_EFFORT), ("gpt-6.2-sol", "low"))
        self.assertEqual(seeds.DEFAULT_WAVES, 1)
        self.assertEqual(len(seeds.WORKER_SEEDS), 4)
        self.assertEqual(seeds.worker_seed("gpt-6.1-sol").max_concurrent, 4)
        self.assertIsNone(seeds.worker_seed("gpt-6.1-terra", "high"))
        self.assertEqual(seeds.BASELINE_POLICY.deadline_seconds(103), 184.5)

    def test_eta_lookup_preserves_unknowns(self):
        standard = TaskUnit("a", "Implement", ())
        dense = replace(standard, tags={"complexity": "dense", "coupling": "low", "domain": "math"})
        self.assertEqual(seeds.eta_prior_seconds(standard), 103)
        self.assertEqual(seeds.eta_prior_seconds(replace(dense, eta_seconds=110)), 110)
        self.assertIsNone(seeds.eta_prior_seconds(dense))
        self.assertIsNone(seeds.eta_prior_seconds(replace(standard, model="gpt-6-luna")))
