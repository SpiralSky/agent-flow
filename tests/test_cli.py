import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from agent_flow.cli import main
from agent_flow.schema import RunState
from agent_flow.state import StateStore
from test_schema import manifest


class CLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.plan = manifest()
        self.manifest = self.repo / "manifest.json"
        self.manifest.write_text(self.plan.to_json())

    def cli(self, *args):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(list(map(str, args)))
        return subprocess.CompletedProcess(args, code, stdout.getvalue(), stderr.getvalue())

    def test_module_entry_point(self):
        env = {**os.environ, "PYTHONPATH": str(Path.cwd() / "src"), "TMPDIR": str(self.repo)}
        result = subprocess.run(
            [sys.executable, "-m", "agent_flow", "validate-manifest", self.manifest],
            capture_output=True, text=True, env=env, cwd=self.repo, timeout=2,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["valid"])

    def test_validate_manifest(self):
        result = self.cli("validate-manifest", self.manifest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["units"], 2)
        self.manifest.write_text("{}")
        invalid = self.cli("validate-manifest", self.manifest)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("required", invalid.stderr)

    def test_check_contracts(self):
        file = self.repo / "service.py"
        file.write_text("class Service:\n    def run(self): pass\n")
        result = self.cli("check-contracts", self.repo, self.manifest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["passed"])
        file.write_text("class Service: pass\n")
        result = self.cli("check-contracts", self.repo, self.manifest)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["failures"][0]["unit_id"], "first")

    def test_inspect_state_and_check_host(self):
        path = self.repo / "state.json"
        store = StateStore(path)
        initial = store.initialize(RunState.for_manifest("r", self.plan))
        latest = store.record(initial, "heartbeat")
        result = self.cli("inspect-state", path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), latest.to_dict())
        host = self.cli("check-host")
        self.assertEqual(host.returncode, 0, host.stderr)
        self.assertEqual(json.loads(host.stdout)["resources"]["light"]["required_kib"], 524288)
