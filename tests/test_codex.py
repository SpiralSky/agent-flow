import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_flow.codex import CodexConfig, CodexProcesses, _planner_prompt, codex_planner
from agent_flow.manager import run_goal
from agent_flow.records import Decision
from agent_flow.runner import Limits, Verification
from agent_flow.schema import ContractSpec, DecisionPolicy, Goal, PlanManifest, TaskUnit, ValidationError
from agent_flow.state import StateStore
from test_smoke_cross_repo import RULES, create_repo, git


USAGE = {"input_tokens": 108, "cached_input_tokens": 30, "output_tokens": 32,
         "reasoning_output_tokens": 9}
FAKE_CODEX = """
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
assert args[:2] == ["exec", "--json"] and args[-1] == "-"
assert Path(args[args.index("-C") + 1]) == Path.cwd()
home = Path(os.environ["CODEX_HOME"])
assert Path(os.environ["HOME"]) == home
assert Path(os.environ["XDG_CONFIG_HOME"]).parent == home
if "ENV_OVERRIDE_TEST" in os.environ:
    assert os.environ["PATH"] == os.environ["ENV_OVERRIDE_TEST"]
    assert os.environ["PYTHONPATH"] == "/override/modules"
    assert "HOST_TEST_SECRET" not in os.environ
else:
    assert "HOST_TEST_SECRET" not in os.environ
found = {path.name for path in home.iterdir()}
assert found in ({"auth.json", "config.toml"}, {"config.toml"})
prompt = sys.stdin.read()

def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)

def message(text):
    emit({"type": "item.completed", "item": {
        "id": "message", "type": "agent_message", "text": text}})

emit({"type": "thread.started", "thread_id": "fake"})
if args[args.index("--sandbox") + 1] == "read-only":
    assert args[args.index("-m") + 1] == "gpt-6.2-sol"
    assert args[args.index("-c") + 1] == 'model_reasoning_effort="low"'
    assert "--skip-git-repo-check" in args and "--worker-test" not in args
    assert found == {"auth.json", "config.toml"}
    inputs, _ = json.JSONDecoder().raw_decode(prompt.split("\\n\\n", 1)[1])
    assert inputs["policy"]["worker_count"] == 4
    goal = inputs["goal"]
    if goal["objective"] == "Inspect committed tree":
        assert {path.name for path in Path.cwd().iterdir()} == {"file.py", "build.gradle"}
        assert "Repository files:\\nbuild.gradle (1 lines)\\nfile.py (1 lines)" in prompt
        assert "synthetic-secret" not in prompt
        assert Path("file.py").read_text() == "VALUE = 0\\n"
        assert "plugins" in Path("build.gradle").read_text()
        assert "contracts only for Python files" in prompt
    else:
        assert not list(Path.cwd().iterdir())
    if goal["objective"] == "invalid JSONL":
        print("not an event", flush=True)
    elif goal["objective"] == "invalid JSON":
        message("{")
    elif goal["objective"] == "invalid schema":
        message(json.dumps({"goal": goal, "units": [], "active_rules": ["one", "two", "three"]}))
    else:
        emit({"type": "turn.completed", "usage": {"input_tokens": 5, "cached_input_tokens": 2, "output_tokens": 3, "reasoning_output_tokens": 1}})
        message("Preparing the plan.")
        message(json.dumps({
            "goal": goal, "units": [{"unit_id": "planned", "objective": "Set value",
                                     "write_files": ["file.py"], "eta_seconds": 5}],
            "active_rules": ["Owned paths only", "Local execution only", "Verify contracts"],
        }, ensure_ascii=False))
else:
    assert args[args.index("--sandbox") + 1] == "workspace-write"
    assert "--worker-test" in args
    assert not Path("AGENTS.md").exists() and not Path(".codex/config.toml").exists()
    assert "Owned write files\\nfile.py" in prompt and "R8 Worker Contingency Playbook" in prompt
    if "Request approval" in prompt:
        message(json.dumps({"event": "boundary", "scope": "external", "reason": "need approval"}))
        time.sleep(30)
    if "Report contract mismatch" in prompt:
        emit({"event": "blocked_contract_mismatch", "reason": "API mismatch"})
        time.sleep(30)
    if "Report a turn failure" in prompt:
        assert args[args.index("-m") + 1] == "gpt-6.1-terra"
        assert args[args.index("-c") + 1] == 'model_reasoning_effort="low"'
        emit({"type": "turn.failed", "error": {"message": "fixture turn failure"}})
        sys.exit(0)
    assert args[args.index("-m") + 1] == "worker-model"
    assert args[args.index("-c") + 1] == 'model_reasoning_effort="medium"'
    item = {"id": "item_2", "type": "command_execution", "command": "local check"}
    emit({"type": "item.started", "item": item})
    if "Hang a tool" in prompt:
        time.sleep(30)
    emit({"type": "item.completed", "item": {**item, "exit_code": 0}})
    Path("file.py").write_text("def value(): return 42\\n")
    emit({"event": "plan_deviation", "reason": "local workaround"})
print("fake diagnostic", file=sys.stderr, flush=True)
emit({"type": "turn.completed", "usage": USAGE})
"""


class CodexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        codex = bin_dir / "codex"
        codex.write_text(f"#!{sys.executable}\nUSAGE = {USAGE!r}\n" + FAKE_CODEX)
        codex.chmod(0o700)
        self.host = self.root / "host-codex"
        self.host.mkdir()
        self.auth = self.host / "auth.json"
        self.auth.write_text('{"token":"offline fixture"}\n')
        self.auth.chmod(0o644)
        (self.host / "config.toml").write_text('[mcp_servers.host]\ncommand = "host-only"\n')
        (self.host / "AGENTS.md").write_text("Host-only instructions\n")
        (self.host / "history.jsonl").write_text("Host history\n")
        self.config = CodexConfig(auth_source=self.host, extra_args=("--worker-test",),
                                  launcher_path=os.pathsep.join((str(bin_dir), os.defpath)))
        self.goal = Goal("codex-test", "Update value", ("value returns 42",))

    def test_planner_prompt_requires_dependencies_for_verifying_units(self):
        prompt = _planner_prompt(self.goal, Decision(DecisionPolicy("balanced"), (), ()))
        self.assertIn(
            "Any documentation or test unit that verifies a newly added CLI command or "
            "symbol must list the implementing unit's ID in depends_on.", prompt)

    def test_planner_prompt_requires_exact_goal_details_in_objectives(self):
        prompt = _planner_prompt(self.goal, Decision(DecisionPolicy("balanced"), (), ()))
        self.assertIn(
            "Copy exact function signatures, field names, defaults, and numeric bounds verbatim from the goal into each unit's objective.",
            prompt)

    def test_planner_prompt_describes_test_and_tag_ownership_rules(self):
        prompt = _planner_prompt(self.goal, Decision(DecisionPolicy("balanced"), (), ()))
        self.assertIn("Run targeted tests for edited modules", prompt)
        self.assertIn("edited source file and its existing paired test in the same unit's write_files", prompt)
        self.assertIn("JSON object mapping 3–5 string keys to string values, never a list", prompt)
        self.assertIn("only 3–4 keys from complexity, coupling, test_weight, and domain", prompt)

    def test_planner_prompt_inventory_and_guidance(self):
        decision = Decision(DecisionPolicy("balanced"), (), ())
        prompt = _planner_prompt(self.goal, decision, repo_files=(("a.py", 2),))
        self.assertIn("Repository files:\na.py (2 lines)", prompt)
        self.assertIn("identify existing code and tests", prompt)
        self.assertIn("each file to at most one unit", prompt)
        self.assertIn("explicit dependencies when work must be ordered", prompt)
        self.assertIn("Never require a unit in active_rules or its objective to invoke a file created by a parallel sibling unit.", prompt)
        self.assertNotIn("Repository files:", _planner_prompt(self.goal, decision))

    def test_planner_inventory_sorted_capped_and_from_head(self):
        files = {f"dir/{i:03}.txt": "one\ntwo\n" for i in range(205)}
        files["empty"] = ""
        repo = create_repo(self.root, "inventory", files)
        (repo / "link").symlink_to("dir/000.txt")
        git(repo, "add", "link")
        git(repo, "commit", "-m", "Add symlink")
        (repo / "dir/000.txt").write_text("changed\n")
        (repo / "uncommitted").write_text("new\n")
        valid = PlanManifest(self.goal, (TaskUnit("edit", "Edit", ("file.py",)),), RULES)
        output = json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": valid.to_json()}}).encode()
        with patch("agent_flow.codex._planner_output", return_value=output) as call:
            codex_planner(self.config, repo=repo)(self.goal, decision=Decision(
                DecisionPolicy("balanced"), (), ()))
        inventory = call.call_args.args[3].split("\nRepository files:\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual(inventory, [f"dir/{i:03}.txt (2 lines)" for i in range(200)])

    def test_planner_retries_schema_error_with_feedback_and_combines_usage(self):
        usage_path = self.root / "usage.json"
        invalid = {"goal": self.goal.to_dict(), "units": [], "active_rules": list(RULES)}
        valid = PlanManifest(self.goal, (TaskUnit("edit", "Edit", ("file.py",)),), RULES).to_dict()
        def output(data):
            return (json.dumps({"type": "turn.completed", "usage": USAGE}) + "\n" +
                    json.dumps({"type": "item.completed", "item": {
                        "type": "agent_message", "text": json.dumps(data)}})).encode()
        with patch("agent_flow.codex._planner_output", side_effect=[output(invalid), output(valid)]) as call:
            result = codex_planner(self.config, usage_path=usage_path)(
                self.goal, Decision(DecisionPolicy("balanced"), (), ()))
        self.assertEqual(result.to_dict(), valid)
        self.assertEqual(call.call_count, 2)
        self.assertIn("manifest requires at least one unit", call.call_args_list[1].args[3])
        self.assertEqual(json.loads(usage_path.read_text()), {k: 2 * v for k, v in USAGE.items()})

    def test_planner_retries_manifest_validation(self):
        decision = Decision(DecisionPolicy("balanced"), (), ())
        invalid = json.dumps({"goal": self.goal.to_dict(), "units": [], "active_rules": list(RULES)})
        def output(message):
            return json.dumps({"type": "item.completed", "item": {
                "type": "agent_message", "text": message}}).encode()
        with patch("agent_flow.codex._planner_output", return_value=output(invalid)) as call:
            with self.assertRaisesRegex(ValidationError, "manifest requires at least one unit"):
                codex_planner(self.config)(self.goal, decision)
            self.assertEqual(call.call_count, 2)
        for malformed in ("{", '{"x": 1, "x": 2}', '{"x": NaN}'):
            with self.subTest(malformed=malformed), patch(
                    "agent_flow.codex._planner_output", return_value=output(malformed)) as call:
                with self.assertRaises(ValidationError):
                    codex_planner(self.config)(self.goal, decision)
                self.assertEqual(call.call_count, 2)

    def test_planner_fenced_manifest_and_goal_retry(self):
        decision = Decision(DecisionPolicy("balanced"), (), ())
        valid = PlanManifest(self.goal, (TaskUnit("edit", "Edit", ("file.py",)),), RULES).to_dict()
        wrong = dict(valid, goal=Goal("other", "Changed", ("criterion",)).to_dict())
        def output(value):
            return (json.dumps({"type": "turn.completed", "usage": USAGE}) + "\n" +
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": value}})).encode()
        usage_path = self.root / "retry-usage.json"
        with patch("agent_flow.codex._planner_output", side_effect=[output(json.dumps(wrong)), output("```json\n" + json.dumps(valid) + "\n```")]) as call:
            result = codex_planner(self.config, usage_path=usage_path)(self.goal, decision)
        self.assertEqual(result.to_dict(), valid)
        self.assertIn("changed the intake goal", call.call_args_list[1].args[3])
        self.assertEqual(json.loads(usage_path.read_text()), {k: 2 * v for k, v in USAGE.items()})
        with patch("agent_flow.codex._planner_output", return_value=output(json.dumps(wrong))) as call:
            with self.assertRaisesRegex(ValidationError, "changed the intake goal"):
                codex_planner(self.config)(self.goal, decision)
            self.assertEqual(call.call_count, 2)

    def test_bridge_normalizes_multiline_and_fenced_signals(self):
        from agent_flow._codex_bridge import _normalize
        for report in ({"event": "boundary", "scope": "external", "reason": "approval"},
                       {"event": "plan_deviation", "reason": "workaround"}):
            for text in (json.dumps(report, indent=2), "```json\n" + json.dumps(report, indent=2) + "\n```"):
                event = {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
                self.assertEqual(list(_normalize(event, self.root)), [report])

    def test_worker_logs_multiline_fenced_signal(self):
        import io
        from agent_flow import _worker
        report = {"event": "plan_deviation", "reason": "workaround"}
        payload = ("```json\n" + json.dumps(report, indent=2) + "\n```\n").encode()
        class Selector:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def register(self, *args): pass
            def get_map(self): return True
            def select(self, timeout): return [True]
        class Stream:
            def fileno(self): return 42
        class Child:
            stdout = Stream()
        class Done(Exception): pass
        log = io.StringIO()
        with patch.object(_worker.selectors, "DefaultSelector", Selector), \
             patch.object(_worker.os, "read", side_effect=[payload, Done]), \
             patch.object(_worker.time, "monotonic", return_value=1):
            with self.assertRaises(Done):
                _worker.supervise(self.root, Child(), log, 1, {"eta": 10, "heartbeat": 10, "tool": 10})
        events = [json.loads(content) for _, content in map(json.loads, log.getvalue().splitlines())
                  if content.startswith('{') and content.endswith('}')]
        self.assertEqual(events, [report])

    def test_missing_process_identity_releases_lock_without_child(self):
        from agent_flow import _worker
        (self.root / "timeouts.json").write_text('{}')
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        with patch.object(sys, "argv", ["worker", str(self.root), str(write_fd), "unused"]), \
             patch.object(_worker, "identity", return_value=None), \
             patch.object(_worker.subprocess, "Popen") as child:
            _worker.main()
        child.assert_not_called()
        self.assertFalse((self.root / "process.json").exists())
        with self.assertRaises(OSError):
            os.fstat(write_fd)

    def run_worker(self, objective, *, config=None, tool_seconds=2,
                   model="worker-model", effort="medium", extra_env=None):
        repo = create_repo(self.root, "repo", {
            "file.py": "def value(): return 0\n",
            "AGENTS.md": "Inherited instructions\n",
            ".codex/config.toml": "Inherited project config\n",
        })
        run_dir = self.root / "run"
        meminfo = self.root / "meminfo"
        meminfo.write_text("MemAvailable: 8000000 kB\n")
        unit = TaskUnit("update", objective, ("file.py",),
                        contracts=(ContractSpec("file.py", ("value",)),),
                        model=model, effort=effort, eta_seconds=2)
        manifest = PlanManifest(self.goal, (unit,), RULES)
        processes = CodexProcesses(self.config if config is None else config)

        def verify(checkout, _):
            return Verification("return 42" in (checkout / "file.py").read_text(),
                                "checked file content")

        limits = Limits(heartbeat_seconds=5, tool_seconds=tool_seconds, retries=0, poll_seconds=0.02)
        with patch.dict(os.environ, {"CODEX_HOME": str(self.host), "HOST_TEST_SECRET": "private"}):
            result = run_goal(repo, run_dir, "codex", self.goal, planner=manifest,
                              processes=processes, verify=verify, limits=limits, meminfo=meminfo,
                              extra_env=extra_env)
        attempt, = run_dir.glob("attempt-*")
        events = tuple(StateStore(run_dir / "state.json").events())
        return result.run, attempt, processes.observe(attempt), events

    def test_explicit_environment_path_wins_over_launcher_path(self):
        path = str(self.root / "bin")
        result, _, observed, _ = self.run_worker(
            "Set value", extra_env={"PATH": path, "ENV_OVERRIDE_TEST": path,
                                    "PYTHONPATH": "/override/modules"})
        self.assertEqual(result.state.status, "passed")
        self.assertEqual(observed.exit_code, 0)

    def test_worker_integrates_and_records_tools_usage_and_clean_home(self):
        before = {path.name: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
                  for path in self.host.iterdir()}
        result, attempt, observed, journal = self.run_worker("Set value")
        self.assertEqual(result.state.status, "passed")
        self.assertEqual(git(result.integration_repo, "show", f"{result.commit}:file.py"),
                         "def value(): return 42")
        self.assertEqual(git(self.root / "repo", "status", "--porcelain"), "")
        tools = [event for _, event in observed.events if event.get("event", "").startswith("tool_")]
        self.assertEqual(tools, [
            {"event": "tool_start", "tool_id": "item_2", "tool": "command"},
            {"event": "tool_end", "tool_id": "item_2", "tool": "command"},
        ])
        raw = (attempt / "codex_events.jsonl").read_bytes()
        events = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual([event.get("type") for event in events],
                         ["thread.started", "item.started", "item.completed", None, "turn.completed"])
        self.assertEqual(raw, b"".join((json.dumps(event) + "\n").encode() for event in events))
        self.assertIn("fake diagnostic", (attempt / "worker.log").read_text())
        self.assertEqual(json.loads((attempt / "usage.json").read_text()), USAGE)
        capture, = (event for event in journal if event.event == "capture_intent")
        self.assertEqual(json.loads(capture.data["deviations"]),
                         [{"event": "plan_deviation", "reason": "local workaround"}])

        home, = (attempt / "home").iterdir()
        self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
        self.assertEqual({p.name for p in home.iterdir()}, {"auth.json", "config.toml"})
        self.assertEqual((home / "auth.json").read_bytes(), before["auth.json"][0])
        self.assertEqual(stat.S_IMODE((home / "auth.json").stat().st_mode), 0o600)
        self.assertNotIn("mcp_servers", (home / "config.toml").read_text())
        self.assertEqual(before, {
            path.name: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
            for path in self.host.iterdir()
        })

    def test_hanging_command_hits_tool_watchdog_without_auth(self):
        config = CodexConfig(extra_args=self.config.extra_args, launcher_path=self.config.launcher_path)
        result, attempt, observed, journal = self.run_worker("Hang a tool", config=config, tool_seconds=0.15)
        self.assertEqual(result.state.status, "failed")
        self.assertFalse(observed.alive)
        self.assertIn({"event": "tool_start", "tool_id": "item_2", "tool": "command"},
                      [event for _, event in observed.events])
        failure, = (event for event in journal if event.event == "worker_failure")
        self.assertEqual(failure.data["reason"], "tool timeout: command")
        self.assertIn(b"item.started", (attempt / "codex_events.jsonl").read_bytes())
        self.assertFalse((attempt / "usage.json").exists())
        self.assertEqual(list((attempt / "home").glob("*/auth.json")), [])

    def test_message_boundary_stops_supervised_codex(self):
        result, attempt, observed, journal = self.run_worker("Request approval")
        self.assertEqual(result.state.status, "escalated")
        self.assertFalse(observed.alive)
        boundary, = (event for event in journal if event.event == "boundary_intent")
        self.assertEqual(boundary.data["scope"], "external")
        self.assertEqual(boundary.data["reason"], "need approval")
        self.assertIn(b"boundary", (attempt / "codex_events.jsonl").read_bytes())

    def test_explicit_contract_stop_is_forwarded(self):
        result, _, observed, journal = self.run_worker("Report contract mismatch")
        self.assertEqual(result.state.unit_statuses["update"], "blocked_contract_mismatch")
        self.assertFalse(observed.alive)
        stop, = (event for event in journal if event.event == "contract_stop_intent")
        self.assertEqual(stop.data["reason"], "API mismatch")

    def test_failed_turn_uses_runner_profile_and_reports_failure(self):
        result, attempt, observed, journal = self.run_worker(
            "Report a turn failure", model=None, effort="low")
        self.assertEqual(result.state.status, "failed")
        self.assertEqual(observed.exit_code, 1)
        self.assertFalse((attempt / "usage.json").exists())
        failure, = (event for event in journal if event.event == "worker_failure")
        self.assertEqual(failure.data["reason"], "fixture turn failure")

    def test_planner_reads_final_message_and_validates_manifest(self):
        config = CodexConfig(auth_source=self.auth, extra_args=self.config.extra_args,
                             launcher_path=self.config.launcher_path)
        goal = Goal("unicode", "Update\u2028value", ("value returns 42",))
        plan = codex_planner(config)(goal, Decision(DecisionPolicy("balanced"), (), ()))
        self.assertEqual(plan, PlanManifest(
            goal, (TaskUnit("planned", "Set value", ("file.py",), eta_seconds=5),), RULES))

    def test_planner_writes_totals_for_completed_turns(self):
        usage_path = self.root / "planner_usage.json"
        plan = codex_planner(self.config, usage_path=usage_path)(
            self.goal, Decision(DecisionPolicy("balanced"), (), ()))
        self.assertEqual(plan.goal, self.goal)
        self.assertEqual(json.loads(usage_path.read_text()), {
            "input_tokens": 113, "cached_input_tokens": 32,
            "output_tokens": 35, "reasoning_output_tokens": 10,
        })

    def test_planner_sees_only_committed_head_of_dirty_repo(self):
        repo = create_repo(self.root, "repo", {
            "file.py": "VALUE = 0\n", "build.gradle": "plugins { id 'java' }\n",
            ".env": "synthetic-secret\n", ".aws/credentials": "synthetic-secret\n",
            ".claude/settings.json": "synthetic-secret\n", ".codex/config.toml": "synthetic-secret\n",
            "AGENTS.md": "synthetic-secret\n", "CLAUDE.md": "synthetic-secret\n",
        })
        (repo / "file.py").write_text("VALUE = 1\n")
        (repo / "staged.txt").write_text("staged\n")
        git(repo, "add", "file.py", "staged.txt")
        (repo / "file.py").write_text("VALUE = 2\n")
        (repo / "untracked.txt").write_text("untracked\n")
        status = git(repo, "status", "--porcelain")
        paths = (".git/HEAD", ".git/index", "file.py", "build.gradle", "staged.txt", "untracked.txt")
        before = {name: (repo / name).read_bytes() for name in paths}
        head = git(repo, "rev-parse", "HEAD")

        goal = Goal("inspect", "Inspect committed tree", ("preserve the caller repo",))
        plan = codex_planner(self.config, repo=repo)(goal, Decision(DecisionPolicy("balanced"), (), ()))

        self.assertEqual(plan.goal, goal)
        self.assertEqual(git(repo, "rev-parse", "HEAD"), head)
        self.assertEqual({name: (repo / name).read_bytes() for name in paths}, before)
        self.assertEqual(git(repo, "status", "--porcelain"), status)

    def test_planner_rejects_bad_jsonl_json_and_schema(self):
        planner = codex_planner(self.config)
        decision = Decision(DecisionPolicy("balanced"), (), ())
        for objective, error in [("invalid JSONL", "Expecting value"),
                                 ("invalid JSON", "Expecting property name"),
                                 ("invalid schema", "manifest requires at least one unit")]:
            with self.subTest(objective=objective):
                with self.assertRaisesRegex(ValidationError, error):
                    planner(Goal("bad", objective, ("fixture",)), decision)
