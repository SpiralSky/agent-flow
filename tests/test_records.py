import tempfile
import unittest
from pathlib import Path

from agent_flow.records import Records, ShadowEvaluation
from agent_flow.schema import Goal, InferenceEntry, RunState, ValidationError
from agent_flow.state import StateStore


class RecordsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.records = Records(self.root / "records.sqlite")

    def test_journal_and_optimizer_replay_preserve_evidence(self):
        store = StateStore(self.root / "state.json")
        state = store.initialize(RunState("run", "goal", {"unit": "pending"}))
        store.record(state, "dispatch", data={"model": "seed"})
        first = self.records.ingest_journal(store)
        self.assertEqual(first, self.records.ingest_journal(store))
        self.assertEqual(self.records.get(first[0])["data"], {"model": "seed"})
        before, after = self.records.ingest_optimizer("eval", {"seconds": 4}, {"seconds": 3})
        self.assertEqual((before, after), self.records.ingest_optimizer("eval", {"seconds": 4}, {"seconds": 3}))
        with self.assertRaises(ValidationError):
            self.records.ingest_optimizer("eval", {"seconds": 4}, {"seconds": 2})
        self.assertEqual(self.records.get(after), {"seconds": 3})

    def test_cited_revisions_contradiction_decay_and_policy(self):
        records = self.records
        positive = records.add("observation", "first", {"supports": True})
        negative = records.add("observation", "next", {"supports": False})
        entry = InferenceEntry("workers", "fewer workers improve speed", (positive,),
                               "2026-01-01T00:00:00Z", 1)
        revision = records.revise(entry, signals={"fast": {"worker_count": 2}})
        self.assertEqual(records.revise(entry, signals={"fast": {"worker_count": 2}}), revision)
        with self.assertRaises(ValidationError):
            records.contradict("workers", ("missing",), observed_at="2026-01-02T00:00:00Z")
        early = records.decide(Goal("g", "work", tradeoff="fast"), as_of="2026-01-01T00:00:00Z")
        self.assertEqual(early[1].policy.worker_count, 2)
        self.assertEqual(early[1].inference_ids, (revision,))
        records.contradict("workers", (negative,), observed_at="2026-01-02T00:00:00Z")
        records.contradict("workers", (negative,), observed_at="2026-01-03T00:00:00Z")
        aged, = records.inferences(as_of="2026-01-31T00:00:00Z")
        self.assertEqual((aged.weight, aged.contradiction_ids), (0.25, (negative,)))
        stale, = records.inferences(as_of="2026-02-01T00:00:00Z")
        self.assertEqual(stale.entry.status, "stale")
        late = records.decide(Goal("g", "work", tradeoff="fast"), as_of="2026-02-01T00:00:00Z")
        self.assertEqual(late[1].policy.worker_count, 4)
        self.assertEqual(late[1].inference_ids, ())
        self.assertEqual(len(records.items("inference")), 1)

    def test_shadow_must_exceed_both_comparators(self):
        base = dict(criteria={"eta_error": "lower", "quality": "higher"},
                    candidate={"eta_error": 2, "quality": 5}, day_one={"eta_error": 4, "quality": 3},
                    inference_guided={"eta_error": 3, "quality": 4},
                    run_ids=tuple("abcdef"), minimum_samples=2, minimum_gain=0.5,
                    matched_run_ids=(("a", "b", "c"), ("d", "e", "f")))
        with self.assertRaises(ValidationError):
            self.records.evaluate_shadow(ShadowEvaluation("unplanned", **base))
        for name in ("offline", "live", "tie"):
            self.records.declare_shadow(name, base["criteria"], minimum_samples=2, minimum_gain=0.5)
        for run_id in base["run_ids"]:
            store = StateStore(self.root / f"{run_id}.json")
            state = store.initialize(RunState(run_id, "goal", {"unit": "pending"}))
            store.record(state, "final_acceptance")
            self.records.ingest_journal(store)
        self.assertEqual(self.records.evaluate_shadow(ShadowEvaluation("offline", **base))[1], "shadow")
        self.assertEqual(self.records.evaluate_shadow(ShadowEvaluation("live", **base, real_runs=True))[1],
                         "promote")
        base["inference_guided"] = {"eta_error": 2, "quality": 4}
        identifier, result = self.records.evaluate_shadow(ShadowEvaluation("tie", **base, real_runs=True))
        self.assertEqual(result, "drop")
        self.assertEqual(self.records.get(identifier)["day_one"], base["day_one"])
