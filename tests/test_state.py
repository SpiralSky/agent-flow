import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent_flow.schema import RunState, ValidationError
from agent_flow.state import StateStore
from test_schema import manifest


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.store = StateStore(Path(temp.name) / "run" / "state.json")
        self.initial = RunState.for_manifest("run1", manifest())

    def test_initialization_is_exclusive_and_inspect_is_read_only(self):
        with self.assertRaises(FileNotFoundError):
            self.store.inspect()
        self.assertFalse(self.store.state_path.parent.exists())
        self.assertEqual(self.store.initialize(self.initial), self.initial)
        self.assertEqual(self.store.inspect(), self.initial)
        with self.assertRaises(FileExistsError):
            self.store.initialize(self.initial)

    def test_state_updates_append_and_reject_stale_writer(self):
        self.store.initialize(self.initial)
        started = replace(self.initial, status="running",
                          unit_statuses={**self.initial.unit_statuses, "first": "running"})
        current = self.store.record(started, "dispatch", unit_id="first", data={"attempt": 1})
        journal = self.store.event_path.read_bytes()
        with self.assertRaisesRegex(ValidationError, "stale"):
            self.store.record(self.initial, "retry")
        with self.assertRaisesRegex(ValidationError, "plan"):
            self.store.record(replace(current, unit_statuses={}), "retry")
        final = self.store.record(replace(current, status="failed"), "finished")
        self.assertTrue(self.store.event_path.read_bytes().startswith(journal))
        self.assertEqual(self.store.resume(), final)
        self.assertEqual([event.sequence for event in self.store.events()], [1, 2])
        self.assertEqual(RunState.from_json(self.store.state_path.read_text()), final)

    def test_replay_after_snapshot_failure_and_truncate_torn_tail(self):
        self.store.initialize(self.initial)
        with patch.object(self.store, "_write_snapshot", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.store.record(replace(self.initial, status="running"), "dispatch")
        with self.store.event_path.open("ab") as stream:
            stream.write(b'{"sequence":')
        self.assertEqual(self.store.inspect().status, "running")
        self.assertFalse(self.store.event_path.read_bytes().endswith(b"\n"))
        latest = self.store.resume()
        self.assertTrue(self.store.event_path.read_bytes().endswith(b"\n"))
        self.assertEqual(latest.event_sequence, 1)
        self.assertEqual(RunState.from_json(self.store.state_path.read_text()), latest)
        self.assertEqual(self.store.record(latest, "heartbeat").event_sequence, 2)

    def test_concurrent_writers_commit_once(self):
        self.store.initialize(self.initial)

        def write():
            try:
                return self.store.record(self.initial, "attempt")
            except ValidationError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: write(), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(len(list(self.store.events())), 1)

    def test_corruption_fails_without_rewrite(self):
        self.store.initialize(self.initial)
        self.store.event_path.write_bytes(b"{}\n")
        with self.assertRaises(ValidationError):
            self.store.resume()
        self.assertEqual(self.store.event_path.read_bytes(), b"{}\n")

    def test_snapshot_ahead_of_journal_fails(self):
        self.store.initialize(self.initial)
        self.store.record(self.initial, "update")
        self.store.event_path.unlink()
        with self.assertRaisesRegex(ValidationError, "ahead"):
            self.store.resume()
