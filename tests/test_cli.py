import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_flow.approvals import Approvals
from agent_flow.cli import main
from agent_flow.records import Records, stable_id
from agent_flow.schema import Goal, PlanManifest, RunState, TaskUnit
from agent_flow.state import StateStore
from test_schema import manifest
from test_smoke_cross_repo import RULES, create_repo, git


FAKE_CODEX = """
import json
import sys
from pathlib import Path

args = sys.argv[1:]
assert Path(args[args.index("-C") + 1]) == Path.cwd()
prompt = sys.stdin.read()
if args[args.index("--sandbox") + 1] == "read-only":
    assert not frozen
    assert args[args.index("-m") + 1] == "planner-fixture"
    assert args[args.index("-c") + 1] == 'model_reasoning_effort="high"'
    assert Path(filename).read_text() == original
    goal = json.loads(prompt.split("\\n\\n", 1)[1])["goal"]
    plan = {"goal": goal, "active_rules": rules, "units": [{
        "unit_id": "update", "objective": "Update the file", "write_files": [filename],
        "eta_seconds": 5, "contracts": [{"path": filename, "provides": ["value"]}],
    }]}
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 11,
        "cached_input_tokens": 4, "output_tokens": 5, "reasoning_output_tokens": 2}}))
    print(json.dumps({"type": "item.completed", "item": {
        "type": "agent_message", "text": json.dumps(plan)}}))
else:
    assert args[args.index("--sandbox") + 1] == "workspace-write"
    assert args[args.index("-m") + 1] == "worker-fixture"
    assert args[args.index("-c") + 1] == 'model_reasoning_effort="medium"'
    assert "Owned write files\\n" + filename in prompt
    assert Path(filename).read_text() == original
    Path(filename).write_text(updated)
print(json.dumps({"type": "turn.completed"}))
"""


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

    def test_digest_module_entry_point(self):
        run = self.repo / "digest-run"
        run.mkdir()
        StateStore(run / "state.json").initialize(
            RunState("run", "goal", {"one": "pending"}))
        backlog = self.repo / "digest-backlog"
        backlog.mkdir()
        (backlog / "backlog_state.json").write_text(json.dumps({
            "status": "running", "total": 2, "passed": 1, "skipped": 0,
            "failed": 0, "results": [{"run_id": "unfinished"}],
        }))
        database = self.repo / "digest.sqlite"
        Records(database)

        def invoke(*args):
            return subprocess.run(
                [sys.executable, "-m", "agent_flow", "digest", *map(str, args)],
                capture_output=True, text=True, cwd=self.repo, timeout=5,
                env={**os.environ, "PYTHONPATH": str(Path.cwd() / "src")})

        for directory, expected in (
                (run, "Status: pending\nUnits: 1 total, 1 pending\nPending approvals: 0\n"),
                (backlog, "Status: running\nGoals: 2 total, 1 passed, 0 skipped, 0 failed\nPending approvals: 0\n")):
            with self.subTest(directory=directory):
                result = invoke(directory, "--records-db", database)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(result.stdout, expected)

        missing = self.repo / "missing"
        result = invoke(missing)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn(f"agent-flow: directory does not exist: {missing}", result.stderr)

        with patch("agent_flow.cli.format_digest", return_value="digest") as formatter:
            result = self.cli("digest", run, "--records-db", database)
        formatter.assert_called_once_with(run, records_db=database)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "digest\n", ""))

    def test_portfolio_text_json_and_records_db(self):
        root = self.repo / "experiments"
        root.mkdir()
        for name, status in (("passed-run", "passed"), ("failed-run", "failed")):
            directory = root / name
            directory.mkdir()
            StateStore(directory / "state.json").initialize(RunState(name, "goal", {}, status=status))
        backlog = root / "active-backlog"
        backlog.mkdir()
        (backlog / "backlog_state.json").write_text(json.dumps({"status": "running", "results": []}))
        os.utime(root / "failed-run" / "state.json", ns=(1_000_000_000, 1_000_000_000))
        os.utime(backlog / "backlog_state.json", ns=(2_000_000_000, 2_000_000_000))
        (root / "unrelated").mkdir()
        details = dict(scope="local", reason="consent", rule="R8", actor="worker")
        Approvals(root / "failed-run" / "approvals.sqlite").request("local", **details)
        shared = self.repo / "shared.sqlite"
        approvals = Approvals(shared)
        approvals.request("one", **details)
        approvals.request("two", **details)

        result = self.cli("portfolio", root)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, "Runs: 3 total, 1 passed, 1 running, 1 failed\n"
                         "Pending approvals: 1\n"
                         "Recent: active-backlog (backlog): running\n"
                         "Recent: failed-run (run): failed\n")
        result = self.cli("portfolio", root, "--json", "--records-db", shared)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), {
            "total": 3, "passed": 1, "running": 1, "failed": 1, "pending_approvals": 2,
            "recent_items": [{"directory": "active-backlog", "kind": "backlog", "status": "running"},
                             {"directory": "failed-run", "kind": "run", "status": "failed"}],
        })
        missing = self.cli("portfolio", root / "missing")
        self.assertEqual(missing.returncode, 2)
        self.assertTrue(missing.stderr.startswith("agent-flow: "))

    def apply_fixture(self, status="passed"):
        target = create_repo(self.repo, "apply-target", {"file.txt": "base\n"})
        run = self.repo / "apply-run"
        run.mkdir()
        integration = run / "integration"
        subprocess.run(["git", "clone", "-q", str(target), str(integration)], check=True)
        (integration / "file.txt").write_text("accepted\n")
        git(integration, "commit", "-qam", "accepted")
        git(integration, "branch", "agent-flow-accepted")
        StateStore(run / "state.json").initialize(RunState("run", "goal", {}, status=status))
        (run / "run_config.json").write_text(json.dumps({"repo": str(target)}))
        fetch_head = target / ".git" / "FETCH_HEAD"
        fetch_head.write_text("sentinel\n")
        return target, run, integration, fetch_head

    def test_batch_and_backlog_adapters(self):
        spec = self.repo / "spec.json"
        for command in ("batch", "backlog"):
            for failed in (False, True):
                outcome = {"failed": int(failed), "status": "stopped" if failed else "passed"}
                with self.subTest(command=command, failed=failed), \
                        patch(f"agent_flow.cli.load_{command}", return_value=("item",)) as load, \
                        patch(f"agent_flow.cli.run_{command}", return_value=outcome) as run:
                    result = self.cli(command, spec)
                    self.assertEqual(result.returncode, int(failed))
                    self.assertEqual(json.loads(result.stdout), outcome)
                    load.assert_called_once_with(spec)
                    if command == "batch":
                        run.assert_called_once_with(("item",), max_parallel=2, records_db=None,
                                                    auth_source=None, codex_bin=None)
                    else:
                        run.assert_called_once_with(Path.cwd(), spec.with_name("spec.json.runs"),
                            ("item",), auto_apply=False, resume=False, stop_on_failure=True, records_db=None,
                            auth_source=None, codex_bin=None, notify_queue=None, notify_cmd=None)
            with patch(f"agent_flow.cli.load_{command}", side_effect=ValueError("bad spec")):
                self.assertEqual(self.cli(command, spec).returncode, 2)
        common = ["--records-db", "db", "--auth-source", "auth", "--codex-bin", "binary"]
        with patch("agent_flow.cli.load_batch", return_value=()), \
                patch("agent_flow.cli.run_batch", return_value={"failed": 0}) as run:
            self.assertEqual(self.cli("batch", spec, "--max-parallel", "4", *common).returncode, 0)
            self.assertEqual(run.call_args.kwargs, {"max_parallel": 4, "records_db": Path("db"),
                "auth_source": Path("auth"), "codex_bin": "binary"})
        with patch("agent_flow.cli.load_backlog", return_value=()), \
                patch("agent_flow.cli.run_backlog", return_value={"status": "passed"}) as run:
            self.assertEqual(self.cli("backlog", spec, "--auto-apply", "--resume", "--continue-on-failure",
                                      "--notify-queue", "queue.json", "--notify-cmd", "adapter --send", *common).returncode, 0)
            self.assertEqual(run.call_args.kwargs, {"auto_apply": True, "resume": True, "stop_on_failure": False,
                "records_db": Path("db"), "auth_source": Path("auth"), "codex_bin": "binary",
                "notify_queue": Path("queue.json"), "notify_cmd": "adapter --send"})
        with patch("agent_flow.cli.load_backlog", return_value=()), \
                patch("agent_flow.cli.run_backlog", return_value={"status": "passed"}) as run:
            self.assertEqual(self.cli("backlog", spec, "--resume").returncode, 0)
            self.assertTrue(run.call_args.kwargs["resume"])
            self.assertFalse(run.call_args.kwargs["auto_apply"])

    def test_notify_command_forwarding(self):
        run_dir = self.repo / "notify-run"
        run_dir.mkdir()
        with patch("agent_flow.cli.export_pending_approvals", return_value={}) as export:
            self.assertEqual(self.cli("notify", run_dir, "--queue-file", "queue.md",
                                      "--notify-cmd", "adapter --send").returncode, 0)
        export.assert_called_once_with(run_dir, Path("queue.md"), notify_cmd="adapter --send")

    def test_backlog_directory_options_are_independent(self):
        spec = self.repo / "spec.json"
        default_work = spec.with_name(spec.name + ".runs")
        for flags, expected_repo, expected_work in (
                ([], Path.cwd(), default_work),
                (["--repo", "repository"], Path("repository"), default_work),
                (["--work-dir", "work"], Path.cwd(), Path("work")),
                (["--repo", "repository", "--work-dir", "work"], Path("repository"), Path("work"))):
            with self.subTest(flags=flags), patch("agent_flow.cli.load_backlog", return_value=()), \
                    patch("agent_flow.cli.run_backlog", return_value={"status": "passed"}) as run:
                self.assertEqual(self.cli("backlog", spec, *flags).returncode, 0)
                self.assertEqual(run.call_args.args, (expected_repo, expected_work, ()))

    def test_status_backlog_snapshot_and_run_precedence(self):
        directory = self.repo / "backlog"
        directory.mkdir()
        snapshot = directory / "backlog_state.json"
        contents = '{ "status": "running", "current_run_id": "caf\u00e9" }\n'
        snapshot.write_text(contents, encoding="utf-8")
        database = self.repo / "missing" / "records.sqlite"
        before = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        with patch("agent_flow.cli.run_status") as run_status:
            result = self.cli("status", directory, "--records-db", database)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, json.dumps(json.loads(contents), sort_keys=True,
                                                       separators=(",", ":")) + "\n")
            run_status.assert_not_called()
        self.assertEqual({p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}, before)
        (directory / "state.json").write_text("{}", encoding="utf-8")
        with patch("agent_flow.cli.run_status", return_value={"status": "pending"}) as run_status:
            result = self.cli("status", directory, "--records-db", database)
            self.assertEqual(json.loads(result.stdout), {"status": "pending"})
            run_status.assert_called_once_with(directory, records_db=database)
        snapshot.unlink()
        (directory / "state.json").unlink()
        with patch("agent_flow.cli.run_status", return_value={"status": "planning"}) as run_status:
            self.assertEqual(self.cli("status", directory, "--records-db", database).returncode, 0)
            run_status.assert_called_once_with(directory, records_db=database)

    def test_environment_delivery_and_resume(self):
        repo, run_dir, args = self.run_command("value.py", "def value(): return 0\n", "def value(): return 42\n")
        binary = self.repo / "fake-codex"
        source = binary.read_text().replace('    Path(filename).write_text(updated)',
            '    import os\n    assert os.environ["FLOW_TEST"] == "last=part"\n    assert os.environ["FLOW_EMPTY"] == ""\n    Path(filename).write_text(updated)')
        binary.write_text(source)
        args.extend(["--env", "FLOW_TEST=first", "--env", "FLOW_TEST=last=part", "--env", "FLOW_EMPTY="])
        verify = "test \"$FLOW_TEST\" = 'last=part' && test -z \"$FLOW_EMPTY\""
        result = self.invoke_run(args, verify)
        self.check_run(result, repo, run_dir, "value.py", "def value(): return 42\n", passed=True)
        settings = json.loads((run_dir / "run_config.json").read_text())
        self.assertEqual(settings["extra_env"], {"FLOW_TEST": "last=part", "FLOW_EMPTY": ""})
        with patch("agent_flow.cli.run_goal") as run:
            run.return_value = SimpleNamespace(run=SimpleNamespace(state=SimpleNamespace(status="passed", unit_statuses={}),
                commit=None, integration_repo=run_dir), decision_id="id", record_ids=())
            self.assertEqual(self.cli("resume", run_dir).returncode, 0)
            self.assertEqual(run.call_args.kwargs["extra_env"], settings["extra_env"])
            self.assertTrue(run.call_args.kwargs["verify"](repo, None).passed)
            for legacy in (None, {}, "absent"):
                if legacy == "absent":
                    settings.pop("extra_env", None)
                else:
                    settings["extra_env"] = legacy
                (run_dir / "run_config.json").write_text(json.dumps(settings))
                self.assertEqual(self.cli("resume", run_dir).returncode, 0)
                self.assertIsNone(run.call_args.kwargs["extra_env"])
        for invalid in ("BAD", "=value"):
            result = self.invoke_run([*args, "--env", invalid], "true")
            self.assertEqual(result.returncode, 2)
            self.assertIn("--env", result.stderr)

    def test_apply_dry_run_apply_and_idempotence(self):
        target, run, integration, fetch_head = self.apply_fixture()
        before = git(target, "rev-parse", "HEAD")
        accepted = git(integration, "rev-parse", "agent-flow-accepted")
        for options in ((), ("--repo", target)):
            result = self.cli("apply", run, "--dry-run", *options)
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = {"applied": False, "dry_run": True, "already_applied": False,
                        "repo": str(target), "before": before, "after": accepted}
            self.assertEqual(result.stdout, json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n")
            self.assertEqual(git(target, "rev-parse", "HEAD"), before)
            self.assertEqual(fetch_head.read_text(), "sentinel\n")
        result = self.cli("apply", run, "--repo", target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["applied"])
        self.assertEqual(git(target, "rev-parse", "HEAD"), accepted)
        fetch_head.write_text("sentinel\n")
        for options in ((), ("--dry-run",)):
            result = self.cli("apply", run, *options)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["already_applied"])
            self.assertEqual(fetch_head.read_text(), "sentinel\n")

    def test_apply_refuses_without_target_writes(self):
        for condition in ("dirty", "non-passed", "non-fast-forward"):
            with self.subTest(condition=condition), tempfile.TemporaryDirectory(dir=self.repo) as temp:
                old = self.repo
                self.repo = Path(temp)
                try:
                    target, run, integration, fetch_head = self.apply_fixture(
                        "failed" if condition == "non-passed" else "passed")
                    if condition == "dirty":
                        (target / "file.txt").write_text("dirty\n")
                    elif condition == "non-fast-forward":
                        (target / "file.txt").write_text("diverged\n")
                        git(target, "commit", "-qam", "diverged")
                    before = git(target, "rev-parse", "HEAD")
                    for options in ((), ("--repo", target), ("--dry-run",)):
                        result = self.cli("apply", run, *options)
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertEqual(result.stdout, "")
                        self.assertTrue(result.stderr)
                        self.assertEqual(git(target, "rev-parse", "HEAD"), before)
                        self.assertEqual(fetch_head.read_text(), "sentinel\n")
                finally:
                    self.repo = old

    def test_diff_stat_and_patch(self):
        run = self.repo / "diff-run"
        repo = run / "integration"
        repo.mkdir(parents=True)
        def git_cmd(*args):
            return subprocess.run(["git", "-C", str(repo), *args], check=True,
                                  capture_output=True, text=True).stdout
        git_cmd("init", "-q")
        git_cmd("config", "user.name", "Test")
        git_cmd("config", "user.email", "test@example.com")
        (repo / "example.txt").write_text("before\n")
        git_cmd("add", "example.txt")
        git_cmd("commit", "-qm", "base")
        base = git_cmd("rev-parse", "HEAD").strip()
        (repo / "example.txt").write_text("after\n")
        git_cmd("commit", "-qam", "change")
        git_cmd("branch", "agent-flow-accepted")
        (run / "plan.json").write_text(json.dumps({"base": base}))
        for flag in ((), ("--patch",)):
            with self.subTest(flag=flag):
                result = self.cli("diff", run, *flag)
                expected = git_cmd("diff", *([] if flag else ["--stat"]),
                                   f"{base}..agent-flow-accepted")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)
                self.assertEqual(result.stderr, "")
        (repo / ".local").mkdir()
        shutil.move(str(repo / ".git"), str(repo / ".local" / "git"))
        for empty in (False, True):
            if empty:
                (repo / ".git").mkdir()
            result = self.cli("diff", run, "--patch")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("+after", result.stdout)
        # The first applicable journal entry takes precedence over plan.json.
        (run / "plan.json").write_text(json.dumps({"base": "invalid"}))
        (run / "state.json.events.jsonl").write_text(
            json.dumps({"event": "launch_intent", "data": {"base": base}}) + "\n")
        self.assertEqual(self.cli("diff", run).returncode, 0)

    def test_diff_missing_paths_and_ref(self):
        run = self.repo / "missing-run"
        result = self.cli("diff", run)
        self.assertEqual(result.returncode, 2)
        self.assertIn("run directory", result.stderr)
        self.assertFalse(run.exists())
        run.mkdir()
        result = self.cli("diff", run)
        self.assertEqual(result.returncode, 2)
        self.assertIn("integration repository", result.stderr)
        repo = run / "integration"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        result = self.cli("diff", run)
        self.assertEqual(result.returncode, 2)
        self.assertIn("agent-flow-accepted", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_module_entry_point(self):
        env = {**os.environ, "PYTHONPATH": str(Path.cwd() / "src"), "TMPDIR": str(self.repo)}
        result = subprocess.run(
            [sys.executable, "-m", "agent_flow", "validate-manifest", self.manifest],
            capture_output=True, text=True, env=env, cwd=self.repo, timeout=2,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["valid"])

    def test_status_module_entry_point_is_read_only(self):
        def invoke(run, database):
            result = subprocess.run(
                [sys.executable, "-m", "agent_flow", "status", str(run), "--records-db", str(database)],
                capture_output=True, text=True, cwd=self.repo, timeout=5,
                env={**os.environ, "PYTHONPATH": str(Path.cwd() / "src")})
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(result.stdout, json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n")
            return data

        missing = self.repo / "missing" / "run"
        database = self.repo / "missing-db" / "records.sqlite"
        self.assertEqual(invoke(missing, database)["status"], "planning")
        self.assertFalse(missing.parent.exists())
        self.assertFalse(database.parent.exists())
        run = self.repo / "status-run"
        store = StateStore(run / "state.json")
        store.initialize(RunState("run", "goal", {"one": "pending"}))
        approvals = Approvals(run / "approvals.sqlite")
        approvals.request("one", scope="local", reason="consent", rule="R8", actor="worker")
        records = Records(self.repo / "records.sqlite")
        records.add("observation", "one", {"value": 1})
        before = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        data = invoke(run, self.repo / "records.sqlite")
        self.assertEqual((data["status"], data["unit_counts"], data["pending_approvals"]),
                         ("pending", {"pending": 1}, 1))
        after = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        self.assertEqual(after, before)

    def test_approval_commands_persist_decisions_and_validate_arguments(self):
        approvals = Approvals(self.repo / "approvals.sqlite")
        details = dict(scope="local", reason="needs consent", rule="R8", actor="worker")
        for request_id in ("allow-request", "deny-request"):
            approvals.request(request_id, **details)

        def invoke(*args):
            return subprocess.run(
                [sys.executable, "-m", "agent_flow", *map(str, args)],
                capture_output=True, text=True, cwd=self.repo, timeout=5,
                env={**os.environ, "PYTHONPATH": str(Path.cwd() / "src")},
            )

        listed = invoke("approvals", self.repo)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout), {"pending_count": 2, "pending": list(approvals.requests())})
        self.assertEqual({item["request_id"] for item in json.loads(listed.stdout)["pending"]},
                         {"allow-request", "deny-request"})
        for request_id, flag, allow in (("allow-request", "--allow", True),
                                        ("deny-request", "--deny", False)):
            with self.subTest(flag=flag):
                result = invoke("approve", self.repo, request_id, flag, "--actor", "user")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), stable_id("response", request_id))
                restarted = Approvals(self.repo / "approvals.sqlite")
                response = restarted.store.get(stable_id("response", request_id))
                self.assertEqual((response["request_id"], response["allow"], response["actor"],
                                  response["rule"]), (request_id, allow, "user", "R8"))
                self.assertEqual(restarted.decide(request_id).action, "allow" if allow else "hold")

        approvals.request("pending-request", **details)
        before = (self.repo / "approvals.sqlite").read_bytes()
        listed = invoke("approvals", self.repo)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout), {
            "pending_count": 1, "pending": [approvals.store.get(stable_id("request", "pending-request"))]})
        self.assertEqual((self.repo / "approvals.sqlite").read_bytes(), before)

        for flags in (("--actor", "user"), ("--allow", "--deny", "--actor", "user"),
                      ("--allow",)):
            with self.subTest(flags=flags):
                result = invoke("approve", self.repo, "allow-request", *flags)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("error:", result.stderr)

    def test_approvals_empty_and_missing_paths(self):
        run = self.repo / "approval-run"
        run.mkdir()
        database = run / "approvals.sqlite"
        for existing in (False, True):
            with self.subTest(database_exists=existing):
                if existing:
                    Approvals(database)
                result = self.cli("approvals", run)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"pending_count": 0, "pending": []})
                self.assertEqual(database.exists(), existing)
        for invalid in (self.repo / "missing-run", database):
            with self.subTest(invalid=invalid):
                result = self.cli("approvals", invalid)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("agent-flow:", result.stderr)

    def test_notify_exports_pending_and_rejects_missing_run(self):
        run = self.repo / "notify-run"
        run.mkdir()
        Approvals(run / "approvals.sqlite").request(
            "request-1", scope="local", reason="needs consent", rule="R8", actor="worker")
        queue = self.repo / "queue" / "pending.md"
        result = self.cli("notify", run, "--queue-file", queue)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"pending_count": 1, "exported_count": 1,
                         "skipped_count": 0, "queue_file": str(queue)})
        content = queue.read_text(encoding="utf-8")
        self.assertIn('approval_id: "request-1"', content)
        repeated = self.cli("notify", run, "--queue-file", queue)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(json.loads(repeated.stdout), {"pending_count": 1, "exported_count": 0,
                         "skipped_count": 1, "queue_file": str(queue)})
        self.assertEqual(queue.read_text(encoding="utf-8"), content)

        missing_queue = self.repo / "missing-queue" / "pending.md"
        missing = self.cli("notify", self.repo / "missing-run", "--queue-file", missing_queue)
        self.assertEqual(missing.returncode, 2)
        self.assertEqual(missing.stdout, "")
        self.assertIn("agent-flow:", missing.stderr)
        self.assertFalse(missing_queue.exists())
        self.assertFalse(missing_queue.parent.exists())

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

    def run_command(self, filename, original, updated, *, frozen=False):
        repo = create_repo(self.repo, "target", {filename: original})
        codex = self.repo / "fake-codex"
        codex.write_text(
            f"#!{sys.executable}\n"
            f"{filename=}\n{original=}\n{updated=}\n{frozen=}\nrules = {RULES!r}\n" + FAKE_CODEX)
        codex.chmod(0o700)
        run_dir = self.repo / "run"
        goal = Goal("fixture-goal", "Update the target", ("File has the new value", "Caller stays clean"),
                    "cheap" if frozen else "balanced", "structured")
        args = ["run", "--repo", str(repo), "--run-dir", str(run_dir),
                "--codex-bin", str(codex), "--model", "worker-fixture", "--effort", "medium",
                "--planner-model", "planner-fixture", "--planner-effort", "high"]
        for criterion in goal.acceptance_criteria:
            args.extend(["--acceptance", criterion])
        if frozen:
            goal_file = self.repo / "goal.txt"
            goal_file.write_text(goal.objective + "\n")
            self.manifest.write_text(PlanManifest(
                goal, (TaskUnit("update", "Update the file", (filename,), eta_seconds=5),),
                RULES).to_json())
            args.extend(["--goal-file", str(goal_file), "--manifest", str(self.manifest),
                         "--tradeoff", "cheap", "--run-id", "fixture-run"])
        else:
            args.extend(["--goal", goal.objective])
        return repo, run_dir, args

    def invoke_run(self, args, verify):
        env = {**os.environ, "PYTHONPATH": str(Path.cwd() / "src")}
        return subprocess.run(
            [sys.executable, "-m", "agent_flow", *args, "--verify-cmd", verify],
            capture_output=True, text=True, env=env, cwd=self.repo, timeout=15,
        )

    def check_run(self, result, repo, run_dir, filename, updated, *, passed):
        self.assertEqual(result.returncode, 0 if passed else 1, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(set(summary), {
            "status", "commit", "integration_repo", "unit_statuses", "decision_id", "record_count",
        })
        self.assertEqual(summary["status"], "passed" if passed else "failed")
        self.assertEqual(summary["unit_statuses"], {"update": "passed"})
        integration = Path(summary["integration_repo"])
        self.assertEqual(integration, run_dir / "integration")
        self.assertEqual(summary["commit"], git(integration, "rev-parse", "agent-flow-accepted"))
        self.assertEqual(git(integration, "show", f"{summary['commit']}:{filename}"), updated.strip())
        records = Records(run_dir / "records.sqlite")
        self.assertIsNotNone(records.get(summary["decision_id"]))
        journal = records.items("journal")
        self.assertGreater(summary["record_count"], 0)
        self.assertEqual(summary["record_count"], len(journal))
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        return journal

    def test_run_plans_and_passes_shell_verification(self):
        original, updated = "def value(): return 0\n", "def value(): return 42\n"
        repo, run_dir, args = self.run_command("value.py", original, updated)
        verify = "echo verifier-ok; grep -qx 'def value(): return 42' value.py"
        result = self.invoke_run(args, verify)
        journal = self.check_run(result, repo, run_dir, "value.py", updated, passed=True)
        self.assertTrue(any(entry["data"].get("evidence") == "verifier-ok\n"
                            for _, entry in journal))
        self.assertEqual((repo / "value.py").read_text(), original)
        self.assertEqual(json.loads((run_dir / "planner_usage.json").read_text()), {
            "input_tokens": 11, "cached_input_tokens": 4,
            "output_tokens": 5, "reasoning_output_tokens": 2,
        })

    def test_planned_run_persists_settings_and_resumes_without_planning(self):
        original, updated = "def value(): return 0\n", "def value(): return 42\n"
        repo, run_dir, args = self.run_command("value.py", original, updated)
        auth = self.repo / "auth.json"
        auth.write_text('{"token":"secret-fixture"}')
        verify = "grep -qx 'def value(): return 42' value.py"
        args.extend(["--auth-source", str(auth), "--tool-timeout", "12"])
        result = self.invoke_run(args, verify)
        self.check_run(result, repo, run_dir, "value.py", updated, passed=True)
        settings_text = (run_dir / "run_config.json").read_text()
        settings = json.loads(settings_text)
        intake = json.loads((run_dir / "intake.json").read_text())
        frozen = json.loads((run_dir / "manifest.json").read_text())
        self.assertEqual(frozen, intake["manifest"])
        self.assertEqual(settings, {
            "repo": str(repo.resolve()), "run_id": intake["run_id"], "verify_cmd": verify,
            "tool_timeout": 12, "codex_bin": str((self.repo / "fake-codex").resolve()),
            "auth_source": str(auth.resolve()), "records_db": None,
            "model": "worker-fixture", "effort": "medium",
            "planner_model": "planner-fixture", "planner_effort": "high", "extra_env": None,
        })
        self.assertNotIn("secret-fixture", settings_text)
        manifest_bytes = (run_dir / "manifest.json").read_bytes()
        with patch("agent_flow.cli.codex_planner", side_effect=AssertionError("planner called")):
            resumed = self.cli("resume", run_dir, "--tool-timeout", "15",
                               "--model", "new-model", "--effort", "high")
        self.check_run(resumed, repo, run_dir, "value.py", updated, passed=True)
        self.assertEqual((run_dir / "manifest.json").read_bytes(), manifest_bytes)

    def test_resume_missing_metadata_reports_clean_error(self):
        run_dir = self.repo / "missing-run"
        run_dir.mkdir()
        for missing in ("manifest.json", "run_config.json"):
            with self.subTest(missing=missing):
                manifest_path = run_dir / "manifest.json"
                if missing == "run_config.json":
                    manifest_path.write_text(self.plan.to_json())
                result = self.cli("resume", run_dir)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("agent-flow:", result.stderr)
                self.assertIn(missing, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_resume_overrides_saved_settings(self):
        repo, run_dir, args = self.run_command("value.py", "def value(): return 0\n",
                                               "def value(): return 42\n")
        initial = self.invoke_run(args, "true")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        frozen = PlanManifest.from_json((run_dir / "manifest.json").read_text())
        intake = json.loads((run_dir / "intake.json").read_text())
        auth = self.repo / "override-auth.json"
        auth.write_text('{}')
        database = self.repo / "override.sqlite"
        binary = self.repo / "fake-codex"
        managed = SimpleNamespace(
            run=SimpleNamespace(state=SimpleNamespace(status="failed", unit_statuses={"update": "passed"}),
                                commit="commit", integration_repo=run_dir / "integration"),
            decision_id="decision", record_ids=("one",),
        )
        with patch("agent_flow.cli.codex_planner", side_effect=AssertionError("planner called")), \
                patch("agent_flow.cli.run_goal", return_value=managed) as run_goal:
            result = self.cli("resume", run_dir, "--verify-cmd", "false", "--tool-timeout", "3.5",
                              "--codex-bin", binary, "--auth-source", auth, "--records-db", database,
                              "--model", "override-worker", "--effort", "high",
                              "--planner-model", "override-planner", "--planner-effort", "medium")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "failed", "commit": "commit", "integration_repo": str(run_dir / "integration"),
            "unit_statuses": {"update": "passed"}, "decision_id": "decision", "record_count": 1,
        })
        call = run_goal.call_args
        self.assertEqual(call.args, (repo.resolve(), run_dir.resolve(), intake["run_id"], frozen.goal))
        self.assertEqual(call.kwargs["planner"], frozen)
        self.assertEqual(call.kwargs["limits"].tool_seconds, 3.5)
        self.assertEqual((call.kwargs["worker_model"], call.kwargs["worker_effort"]),
                         ("override-worker", "high"))
        self.assertEqual(call.kwargs["processes"].config.auth_source, auth.resolve())
        self.assertEqual(call.kwargs["processes"].config.codex_bin, str(binary.resolve()))
        self.assertFalse(call.kwargs["verify"](repo, frozen).passed)
        self.assertTrue(database.exists())

    def test_run_exits_one_when_shell_verification_fails(self):
        original, updated = "def value(): return 0\n", "def value(): return 42\n"
        repo, run_dir, args = self.run_command("value.py", original, updated)
        result = self.invoke_run(args, "echo verifier-failed >&2; exit 7")
        journal = self.check_run(result, repo, run_dir, "value.py", updated, passed=False)
        self.assertTrue(any(entry["data"].get("evidence") == "verifier-failed\n"
                            for _, entry in journal))

    def test_run_integrates_non_python_frozen_manifest(self):
        original, updated = "class Main {}\n", "class Main { int value = 42; }\n"
        repo, run_dir, args = self.run_command("Main.java", original, updated, frozen=True)
        result = self.invoke_run(args, "grep -qx 'class Main { int value = 42; }' Main.java")
        self.check_run(result, repo, run_dir, "Main.java", updated, passed=True)
        self.assertFalse((run_dir / "planner_usage.json").exists())

    def test_shared_records_across_runs_and_reports(self):
        original, updated = "def value(): return 0\n", "def value(): return 42\n"
        _, first_dir, args = self.run_command("value.py", original, updated)
        shared = self.repo / "shared.sqlite"
        summaries = []
        for run_id, directory in (("first-run", first_dir), ("second-run", self.repo / "run-2")):
            run_args = list(args)
            run_args[run_args.index("--run-dir") + 1] = str(directory)
            run_args.extend(["--run-id", run_id, "--records-db", str(shared)])
            result = self.invoke_run(run_args, "true")
            self.assertEqual(result.returncode, 0, result.stderr)
            summaries.append(json.loads(result.stdout))
            self.assertFalse((directory / "records.sqlite").exists())

        with sqlite3.connect(shared) as db:
            rows = db.execute("SELECT kind, payload FROM history ORDER BY rowid").fetchall()
        counts = {}
        journal_ids = []
        for kind, payload in rows:
            counts[kind] = counts.get(kind, 0) + 1
            if kind == "journal":
                journal_ids.append(json.loads(payload)["run_id"])
        self.assertGreater(journal_ids.count("first-run"), 1)
        self.assertGreater(journal_ids.count("second-run"), 1)
        self.assertEqual(set(journal_ids), {"first-run", "second-run"})
        with sqlite3.connect(shared) as db:
            for summary in summaries:
                self.assertIsNotNone(db.execute("SELECT 1 FROM history WHERE id = ? AND kind = ?",
                                                (summary["decision_id"], "decision")).fetchone())
        records = self.cli("records", shared)
        self.assertEqual(records.returncode, 0, records.stderr)
        expected = {"record_counts": counts, "run_ids": ["second-run", "first-run"]}
        self.assertEqual(records.stdout, json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n")
        for index, directory in enumerate((first_dir, self.repo / "run-2"), 1):
            attempt = directory / "attempt-extra"
            attempt.mkdir()
            (attempt / "usage.json").write_text(json.dumps({"input_tokens": index * 17}))
            report = self.cli("report", directory, "--records-db", shared)
            self.assertEqual(report.returncode, 0, report.stderr)
            data = json.loads(report.stdout)
            self.assertEqual(data["record_counts"], counts)
            self.assertEqual(data["status"], summaries[index - 1]["status"])
            self.assertEqual(data["unit_statuses"], summaries[index - 1]["unit_statuses"])
            self.assertEqual(data["token_totals"]["input_tokens"], index * 17)
            default = self.cli("report", directory)
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertEqual(json.loads(default.stdout)["record_counts"], {})

    def test_shadow_status_command(self):
        database = self.repo / "shadow.sqlite"
        records = Records(database)
        records.add("optimizer", "orphan", {"duration": 9})
        before = database.read_bytes()
        result = self.cli("shadow-status", database)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        expected = {"optimizer_comparisons": [], "uncorrelated_optimizer": [
            {"record_id": stable_id("optimizer", "orphan"), "payload": {"duration": 9}}],
            "shadow_candidates": [], "promotion_ready": False}
        self.assertEqual(result.stdout, json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n")
        self.assertEqual(database.read_bytes(), before)

        missing = self.repo / "missing" / "shadow.sqlite"
        result = self.cli("shadow-status", missing)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("agent-flow:", result.stderr)
        self.assertIn(str(missing), result.stderr)
        self.assertFalse(missing.parent.exists())

    def test_history_command(self):
        database = self.repo / "history.sqlite"
        store = StateStore(self.repo / "history-run" / "state.json")
        state = store.initialize(RunState("history-run", "goal", {"one": "pending"}))
        store.record(state, "launch_intent", data={"attempt_id": "attempt-one"})
        Records(database).ingest_journal(store)
        result = self.cli("history", database)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        expected = {"total_runs": 1, "runs": [
            {"run_id": "history-run", "status": "pending", "unit_count": 1,
             "attempt_count": 1, "failure_reasons": [],
             "timing": {"estimated_seconds": 0.0, "elapsed_seconds": 0.0}}],
            "counts_by_status": {"pending": 1}, "top_failure_reasons": []}
        self.assertEqual(result.stdout, json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n")

        missing = self.repo / "missing" / "history.sqlite"
        result = self.cli("history", missing)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("agent-flow:", result.stderr)
        self.assertIn(str(missing), result.stderr)
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    def test_calibrate_module_entry_point(self):
        database = self.repo / "calibration.sqlite"
        records = Records(database)
        records.add("journal", "launch", {"run_id": "run", "sequence": 1,
                    "event": "launch_intent", "unit_id": "one",
                    "data": {"attempt_id": "attempt", "eta_seconds": 10,
                             "model": "model", "effort": "high"}})
        records.add("journal", "finish", {"run_id": "run", "sequence": 2,
                    "event": "finished", "unit_id": "one",
                    "data": {"attempt_id": "attempt", "elapsed_seconds": 15}})
        before = database.read_bytes()

        def invoke(path):
            return subprocess.run(
                [sys.executable, "-m", "agent_flow", "calibrate", str(path)],
                capture_output=True, text=True, cwd=self.repo, timeout=5,
                env={**os.environ, "PYTHONPATH": str(Path.cwd() / "src")})

        result = invoke(database)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        metrics = {"sample_count": 1, "mae_seconds": 5, "median_ratio": 1.5,
                   "scaled_mae_seconds": 0.0}
        expected = {**metrics, "groups": [{"model": "model", "effort": "high", **metrics}], "by_repo": []}
        self.assertEqual(result.stdout, json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n")
        self.assertEqual(database.read_bytes(), before)

        missing = self.repo / "missing" / "records.sqlite"
        result = invoke(missing)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("agent-flow:", result.stderr)
        self.assertIn(str(missing), result.stderr)
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    def test_records_missing_database_does_not_create_file(self):
        missing = self.repo / "missing" / "records.sqlite"
        result = self.cli("records", missing)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("agent-flow:", result.stderr)
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    def test_run_rejects_invalid_config(self):
        _, _, args = self.run_command("Main.java", "class Main {}\n", "", frozen=True)
        args[args.index("--tradeoff") + 1] = "fast"
        result = self.invoke_run(args, "true")
        self.assertEqual(result.returncode, 2)
        self.assertIn("must match the manifest", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_run_passes_tool_timeout_to_limits(self):
        _, run_dir, args = self.run_command("Main.java", "class Main {}\n", "", frozen=True)
        managed = SimpleNamespace(
            run=SimpleNamespace(state=SimpleNamespace(status="passed", unit_statuses={}),
                                commit="commit", integration_repo=run_dir),
            decision_id="decision", record_ids=(),
        )
        for extra, expected in (([], 180), (["--tool-timeout", "0.25"], 0.25)):
            with self.subTest(extra=extra), patch("agent_flow.cli.run_goal", return_value=managed) as run_goal:
                result = self.cli(*args, "--verify-cmd", "true", *extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                run_goal.assert_called_once()
                self.assertEqual(run_goal.call_args.kwargs["limits"].tool_seconds, expected)
                self.assertIsNone(run_goal.call_args.kwargs["extra_env"])

    def test_verification_timeout_reports_failure(self):
        repo, run_dir, args = self.run_command("value.py", "def value(): return 0\n", "def value(): return 42\n")
        result = self.invoke_run([*args, "--tool-timeout", "0.5"], "sleep 2")
        self.assertEqual(result.returncode, 1, result.stderr)
        journal = Records(run_dir / "records.sqlite").items("journal")
        self.assertTrue(any("timed out" in (entry["data"].get("evidence") or "")
                            for _, entry in journal))

    def test_run_rejects_invalid_tool_timeout_before_dispatch(self):
        _, _, args = self.run_command("Main.java", "class Main {}\n", "", frozen=True)
        for value in ("invalid", "0", "-1", "nan", "inf", "-inf"):
            with self.subTest(value=value), patch("agent_flow.cli._run") as dispatch:
                stderr = io.StringIO()
                stdout = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                    main([*args, "--verify-cmd", "true", f"--tool-timeout={value}"])
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn("usage:", stderr.getvalue())
                self.assertIn("error:", stderr.getvalue())
                self.assertIn("tool timeout must be a positive finite number", stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())
                dispatch.assert_not_called()
