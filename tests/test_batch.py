import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from agent_flow.batch import BatchItem, load_batch, main, run_batch


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "goal").write_text("goal")
        self.spec = self.root / "spec.json"
        self.entry = {"run_id": "one", "repo": ".", "run_dir": "run",
                      "goal_file": "goal", "acceptance": ["first", "second"],
                      "verify_cmd": "true"}

    def write_spec(self, data):
        self.spec.write_text(json.dumps(data))

    def test_load_and_invalid_specs(self):
        self.write_spec([self.entry])
        item, = load_batch(self.spec)
        self.assertEqual(item.acceptance, ("first", "second"))
        self.assertEqual(item.repo, self.root)
        self.write_spec([self.entry, self.entry])
        with self.assertRaises(ValueError):
            load_batch(self.spec)
        self.write_spec([{key: value for key, value in self.entry.items() if key != "acceptance"}])
        with self.assertRaises(ValueError):
            load_batch(self.spec)
        self.spec.write_text("{")
        with self.assertRaises(ValueError):
            load_batch(self.spec)

    def test_concurrency_and_order(self):
        items = tuple(BatchItem(str(i), self.root, self.root, self.root / "goal", ("ok",), "true") for i in range(4))
        barrier = threading.Barrier(2, timeout=3)
        lock = threading.Lock()
        active = 0
        peak = 0
        completed = []
        release_first = threading.Event()
        def runner(item):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            if item.run_id in ("0", "1"):
                barrier.wait()
                if item.run_id == "0":
                    self.assertTrue(release_first.wait(3))
                else:
                    with lock:
                        completed.append(item.run_id)
                    release_first.set()
            if item.run_id != "1":
                with lock:
                    completed.append(item.run_id)
            with lock:
                active -= 1
            return {"exit_code": int(item.run_id == "2"), "commit": item.run_id}
        result = run_batch(items, max_parallel=2, runner=runner)
        self.assertEqual(peak, 2)
        self.assertLess(completed.index("1"), completed.index("0"))
        self.assertEqual([r["run_id"] for r in result["results"]], ["0", "1", "2", "3"])
        self.assertEqual((result["total"], result["passed"], result["failed"]), (4, 3, 1))
        with self.assertRaises(ValueError):
            run_batch(items, max_parallel=0)

    def test_default_runner_flags_and_environment(self):
        self.write_spec([self.entry])
        item, = load_batch(self.spec)
        completed = subprocess.CompletedProcess([], 0, '{"status":"passed","commit":"abc"}', '')
        with patch("agent_flow.batch.subprocess.run", return_value=completed) as run:
            result = run_batch((item,), records_db=self.root / "db", auth_source=self.root / "auth", codex_bin=self.root / "codex")
        args, kwargs = run.call_args
        command = args[0]
        self.assertEqual(command[:4], [__import__('sys').executable, "-m", "agent_flow", "run"])
        self.assertEqual([command[i + 1] for i, flag in enumerate(command) if flag == "--acceptance"], ["first", "second"])
        for flag in ("--records-db", "--auth-source", "--codex-bin", "--planner-model", "--planner-effort", "--tradeoff"):
            self.assertIn(flag, command)
        self.assertEqual(kwargs["env"].get("PYTHONPATH"), os.environ.get("PYTHONPATH"))
        self.assertEqual(result["results"][0]["commit"], "abc")

    def test_main_exit_codes(self):
        self.write_spec([self.entry])
        with patch("agent_flow.batch.subprocess.run", return_value=subprocess.CompletedProcess([], 0, '{"status":"passed"}', '')):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(self.spec)]), 0)
        self.write_spec([self.entry, {**self.entry, "run_id": "two"}])
        def fake_run(command, **kwargs):
            code = int(command[command.index("--run-id") + 1] == "two")
            return subprocess.CompletedProcess(command, code, '', 'failure' if code else '')
        with patch("agent_flow.batch.subprocess.run", side_effect=fake_run):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(self.spec)]), 1)
        self.spec.write_text("bad json")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main([str(self.spec)]), 2)
            self.assertEqual(main([str(self.spec), "--max-parallel", "invalid"]), 2)


if __name__ == "__main__":
    unittest.main()
