import os
import json
import shutil
import tempfile
from unittest.mock import patch
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO

from agent_flow.cli import main
from agent_flow.runner import GitError, Limits, LocalGit, LocalProcesses, Observation, Runner, Verification
from agent_flow.schema import ContractSpec, DecisionPolicy, FileSlice, Goal, PlanManifest, RunState, TaskUnit, ValidationError
from agent_flow.state import StateStore
from test_smoke_cross_repo import RULES, SimulatedCrash, create_repo, git, worker


class FakeProcesses:
    def __init__(self, script):
        self.script = script
        self.attempts = []
        self.observations = {}
        self.stopped = []
        self.now = 0

    def launch(self, attempt, lock_fd):
        self.attempts.append(attempt)
        self.observations[attempt.directory] = self.script(attempt, self.now)

    def observe(self, directory):
        return self.observations.get(directory, Observation())

    def stop(self, directory):
        self.stopped.append(directory)

    def advance(self, seconds):
        self.now += seconds


class RunnerTests(unittest.TestCase):
    def test_snapshot_respects_ignores_and_checks_actual_changes(self):
        repo = create_repo(self.root, "snapshot", {".gitignore": ".pytest_cache/\nbuild/\n.gradle/\n__pycache__/\n.env\n",
                                                   "tracked": "old", "deleted": "old"})
        adapter = LocalGit()
        base = adapter.revision(repo)
        for name in (".pytest_cache", "build", ".gradle", "__pycache__"):
            (repo / name).mkdir()
            (repo / name / "junk").write_text("ignored")
        (repo / "tracked").write_text("new")
        (repo / "deleted").unlink()
        git(repo, "add", "-A")
        candidate = adapter.snapshot(repo, base, ("tracked", "deleted"))
        self.assertEqual(set(adapter.changes(repo, base, candidate)), {"tracked", "deleted"})
        (repo / "unowned").write_text("bad")
        with self.assertRaisesRegex(ValidationError, "unowned"):
            adapter.snapshot(repo, base, ("tracked", "deleted"))
        (repo / "unowned").unlink()
        (repo / ".env").write_text("secret")
        with self.assertRaisesRegex(ValidationError, "excluded"):
            adapter.snapshot(repo, base, ("tracked", "deleted"))

    def test_empty_worker_results_and_opt_in(self):
        for name, paths, allow, status in (("reject", ("file.py",), False, "blocked"),
                                           ("allow", ("file.py",), True, "passed"),
                                           ("readonly", (), False, "passed")):
            with self.subTest(name=name):
                processes = FakeProcesses(lambda _, now: Observation(now, now, 0))
                runner = self.runner((TaskUnit("a", "work", paths, allow_empty=allow),), processes,
                                     limits=Limits(autofixes=0), path=name)
                result = runner.run()
                self.assertEqual(result.state.status, status)
                if name == "reject":
                    self.assertTrue(any("no changes" in (e.data.get("reason") or "")
                                        for e in runner.store.events()))

    def test_setup_once_per_run_with_poll_and_resume(self):
        processes = FakeProcesses(lambda _, now: Observation(started=now, alive=True))
        runner = self.runner((TaskUnit("a", "work", ()),), processes, path="poll")
        def finish(seconds):
            attempt = processes.attempts[0]
            processes.observations[attempt.directory] = Observation(0, 0, 0)
            processes.advance(seconds)
        runner.sleep = finish
        with patch.object(runner, "_setup", wraps=runner._setup) as setup, \
             patch.object(runner.store, "resume", wraps=runner.store.resume) as resume:
            self.assertEqual(runner.run().state.status, "passed")
            self.assertEqual(setup.call_count, 1)
            self.assertGreater(resume.call_count, 1)
        resumed = self.runner((TaskUnit("a", "work", ()),), processes, path="poll")
        with patch.object(resumed, "_setup", wraps=resumed._setup) as setup:
            self.assertEqual(resumed.run().state.status, "passed")
            self.assertEqual(setup.call_count, 1)

    def test_alternate_git_layout_end_to_end(self):
        for empty in (False, True):
            with self.subTest(empty=empty):
                repo = create_repo(self.root, f"alternate-{empty}", {"file.txt": "base\n"})
                (repo / ".local").mkdir()
                shutil.move(str(repo / ".git"), str(repo / ".local" / "git"))
                if empty:
                    (repo / ".git").mkdir()
                adapter = LocalGit()
                base = adapter.pin(repo)
                (repo / "untracked.txt").write_text("dirty")
                with self.assertRaises(ValidationError):
                    adapter.pin(repo)
                (repo / "untracked.txt").unlink()
                run = self.root / f"alternate-run-{empty}"
                run.mkdir()
                integration = run / "integration"
                adapter.prepare(repo, integration, base)
                exported = self.root / f"export-{empty}"
                adapter.export_head(repo, exported)
                self.assertEqual((exported / "file.txt").read_text(), "base\n")
                self.assertFalse((exported / ".git").exists())
                (integration / "file.txt").write_text("accepted\n")
                git(integration, "commit", "-qam", "accepted")
                git(integration, "branch", "agent-flow-accepted")
                (integration / ".local").mkdir()
                shutil.move(str(integration / ".git"), str(integration / ".local" / "git"))
                if empty:
                    (integration / ".git").mkdir()
                StateStore(run / "state.json").initialize(RunState("run", "goal", {}, status="passed"))
                (run / "run_config.json").write_text(json.dumps({"repo": str(repo)}))
                (repo / "file.txt").write_text("dirty\n")
                with redirect_stdout(StringIO()):
                    self.assertEqual(main(["apply", str(run)]), 2)
                (repo / "file.txt").write_text("base\n")
                with redirect_stdout(StringIO()):
                    self.assertEqual(main(["apply", str(run)]), 0)
                self.assertEqual((repo / "file.txt").read_text(), "accepted\n")

    def test_default_tool_timeout(self):
        self.assertEqual(Limits().tool_seconds, 180)

    def test_root_commit_is_stable_across_clones(self):
        clone = self.root / "clone"
        git(self.root, "clone", str(self.repo), str(clone))
        original = LocalGit().root_commit(self.repo)
        (clone / "file.py").write_text("VALUE = 1\n")
        git(clone, "add", "file.py")
        git(clone, "-c", "user.name=test", "-c", "user.email=test@example.com",
            "commit", "-m", "next")
        self.assertEqual(LocalGit().root_commit(clone), original)

    def test_calibration_and_lookup_fallback(self):
        for name, multiplier, expected in (("neutral", 1.0, 10), ("floor", 2.0, 30),
                                           ("scaled", 4.0, 40)):
            with self.subTest(name=name):
                calls = []
                processes = FakeProcesses(lambda _, now: Observation(now, now, 0))
                runner = self.runner((TaskUnit("a", "work", (), eta_seconds=10),), processes,
                                     path=name)
                runner.eta_calibrator = lambda *args: calls.append(args) or multiplier
                runner.run()
                data = next(e.data for e in runner.store.events() if e.event == "launch_intent")
                self.assertEqual(calls, [(LocalGit().root_commit(self.repo), data["model"], data["effort"])])
                self.assertEqual(data["repo_key"], data["repository_id"])
                self.assertEqual((data["raw_eta_seconds"], data["eta_multiplier"], data["eta_seconds"]),
                                 (10, multiplier, expected))
                self.assertEqual(data["deadline_seconds"], runner.policy.deadline_seconds(expected))
        class BrokenGit(LocalGit):
            def root_commit(self, repo):
                raise GitError("lookup failed")
        processes = FakeProcesses(lambda _, now: Observation(now, now, 0))
        runner = Runner(self.repo, self.root / "failure", PlanManifest(self.goal,
                        (TaskUnit("a", "work", (), eta_seconds=10),), RULES), "failure",
                        processes, lambda *_: Verification(True, "passed"), git=BrokenGit(),
                        meminfo=self.meminfo, eta_calibrator=lambda *_: self.fail("unexpected lookup"))
        runner.run()
        data = next(e.data for e in runner.store.events() if e.event == "launch_intent")
        self.assertIsNone(data["repository_id"])
        self.assertIsNone(data["repo_key"])
        self.assertEqual(data["eta_seconds"], 10)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = create_repo(self.root, "repo", {"file.py": "VALUE = 0\n"})
        self.meminfo = self.root / "meminfo"
        self.meminfo.write_text("MemAvailable: 8000000 kB\n")
        self.goal = Goal("goal", "finish locally", ("check locally",))

    def runner(self, units, processes, limits=Limits(), *, path="run", verify=None):
        return Runner(self.repo, self.root / path, PlanManifest(self.goal, units, RULES),
                      path, processes, verify or (lambda *_: Verification(True, "passed")),
                      limits=limits, meminfo=self.meminfo, clock=lambda: processes.now,
                      sleep=processes.advance)

    def test_extra_env_precedence_and_resume(self):
        class CrashBeforeLaunch(FakeProcesses):
            def launch(self, attempt, lock_fd):
                raise SimulatedCrash

        units = (TaskUnit("a", "work", ()),)
        manifest = PlanManifest(self.goal, units, RULES)
        options = dict(meminfo=self.meminfo, extra_env={"PATH": "/override", "PYTHONPATH": "/modules"})
        with patch.dict(os.environ, {"WORKER_HOST_VALUE": "inherited", "HOME": "/host"}):
            with self.assertRaises(SimulatedCrash):
                Runner(self.repo, self.root / "env", manifest, "env",
                       CrashBeforeLaunch(None), lambda *_: Verification(True, "ok"), **options).run()
            processes = FakeProcesses(lambda _, now: Observation(now, now, 0))
            runner = Runner(self.repo, self.root / "env", manifest, "env", processes,
                            lambda *_: Verification(True, "ok"), meminfo=self.meminfo,
                            clock=lambda: processes.now, sleep=processes.advance)
            runner.run()
        env = processes.attempts[0].environment
        self.assertEqual(env["PATH"], "/override")
        self.assertEqual(env["PYTHONPATH"], "/modules")
        self.assertNotIn("WORKER_HOST_VALUE", env)
        self.assertNotEqual(env["HOME"], "/host")
        self.assertTrue(processes.attempts[0].path_overridden)

    def test_resume_updates_runtime_overrides_and_preserves_identity(self):
        class CrashBeforeLaunch(FakeProcesses):
            def launch(self, attempt, lock_fd):
                raise SimulatedCrash

        manifest = PlanManifest(self.goal, (TaskUnit("a", "work", ()),), RULES)
        directory = self.root / "overrides"
        with self.assertRaises(SimulatedCrash):
            Runner(self.repo, directory, manifest, "overrides", CrashBeforeLaunch(None),
                   lambda *_: Verification(True, "ok"), meminfo=self.meminfo).run()
        processes = FakeProcesses(lambda _, now: Observation(now, now, 0))
        limits = Limits(tool_seconds=17)
        runner = Runner(self.repo, directory, manifest, "overrides", processes,
                        lambda *_: Verification(True, "ok"), meminfo=self.meminfo,
                        limits=limits, worker_model="new-model", worker_effort="high",
                        clock=lambda: processes.now, sleep=processes.advance)
        runner.run()
        attempt = processes.attempts[0]
        self.assertEqual((attempt.unit.model, attempt.unit.effort, attempt.tool_seconds),
                         ("new-model", "high", 17))
        saved = json.loads((directory / "plan.json").read_text())
        self.assertEqual(saved["worker_overrides"], {"model": "new-model", "effort": "high"})
        self.assertEqual(saved["limits"]["tool_seconds"], 17)
        for field, value in (("run_id", "other"), ("repo", "/other"),
                             ("manifest", {}), ("policy", {}), ("context", {"x": 1}),
                             ("partial_verification", True)):
            with self.subTest(field=field):
                (directory / "plan.json").write_text(json.dumps({**saved, field: value}))
                with self.assertRaises(ValidationError):
                    runner._setup()
        (directory / "plan.json").write_text(json.dumps(saved))

    def test_resume_legacy_plan_without_worker_overrides(self):
        processes = FakeProcesses(lambda _, now: Observation(now, now, 0))
        runner = self.runner((TaskUnit("a", "work", ()),), processes)
        runner._setup()
        path = runner.directory / "plan.json"
        saved = json.loads(path.read_text())
        saved.pop("worker_overrides", None)
        path.write_text(json.dumps(saved))
        resumed = Runner(self.repo, runner.directory, runner.manifest, runner.run_id, processes,
                         lambda *_: Verification(True, "ok"), meminfo=self.meminfo,
                         worker_model="model")
        resumed._setup()
        self.assertEqual(json.loads(path.read_text())["worker_overrides"], {"model": "model"})

    def test_parallel_processes_and_dependencies(self):
        def script(attempt, now):
            (attempt.checkout / (attempt.unit.unit_id + ".txt")).write_text("changed")
            if attempt.unit.unit_id == "a":
                return Observation(started=now, alive=True)
            return Observation(started=now, finished=now, exit_code=0)
        processes = FakeProcesses(script)

        def release_first(seconds):
            self.assertEqual([a.unit.unit_id for a in processes.attempts], ["a", "b"])
            first = processes.attempts[0]
            processes.observations[first.directory] = Observation(0, 0, 0)
            processes.advance(seconds)

        units = (TaskUnit("a", "first", ("a.txt",)), TaskUnit("b", "independent", ("b.txt",)),
                 TaskUnit("c", "dependent", ("c.txt",), depends_on=("a",)))
        runner = self.runner(units, processes)
        runner.sleep = release_first
        result = runner.run()
        self.assertEqual(result.state.status, "passed")
        self.assertEqual([a.unit.unit_id for a in processes.attempts], ["a", "b", "c"])
        self.assertTrue((processes.attempts[2].checkout / "a.txt").is_file())
        events = tuple(runner.store.events())
        self.assertEqual([e.unit_id for e in events if e.event == "integrated"], ["a", "b", "c"])

    def test_integration_wave_ordering(self):
        cases = (
            ("explicit", (TaskUnit("a", "work", (), integration_wave=2),
                          TaskUnit("b", "work", (), integration_wave=0),
                          TaskUnit("c", "work", ())), False, ["b", "a", "c"]),
            ("ties", (TaskUnit("a", "work", (), integration_wave=1),
                      TaskUnit("b", "work", (), integration_wave=1),
                      TaskUnit("c", "work", (), integration_wave=0)), False, ["c", "a", "b"]),
            ("precedence", (TaskUnit("a", "work", ("file.py",), integration_wave=9, allow_empty=True),
                            TaskUnit("b", "work", ("file.py",), integration_wave=0, allow_empty=True),
                            TaskUnit("c", "work", (), depends_on=("a",), integration_wave=0),
                            TaskUnit("d", "work", (), integration_wave=1)), False,
             ["d", "a", "b", "c"]),
            ("policy", (TaskUnit("a", "work", ()),
                        TaskUnit("b", "work", (), depends_on=("a",)),
                        TaskUnit("c", "work", ())), True, ["a", "c", "b"]),
            ("legacy", (TaskUnit("a", "work", ()),
                        TaskUnit("b", "work", (), depends_on=("a",)),
                        TaskUnit("c", "work", ())), False, ["a", "b", "c"]),
        )
        for name, units, enabled, expected in cases:
            with self.subTest(name=name):
                def script(attempt, now):
                    if attempt.unit.unit_id == "a":
                        return Observation(started=now, alive=True)
                    return Observation(started=now, finished=now, exit_code=0)
                processes = FakeProcesses(script)
                runner = self.runner(units, processes, path=name)
                runner.policy = DecisionPolicy(self.goal.tradeoff, integration_wave=enabled)
                def release(seconds):
                    first = processes.attempts[0]
                    processes.observations[first.directory] = Observation(0, 0, 0)
                    processes.advance(seconds)
                runner.sleep = release
                self.assertEqual(runner.run().state.status, "passed")
                events = tuple(runner.store.events())
                self.assertEqual([e.unit_id for e in events if e.event == "integrated"], expected)

    def test_launch_recovery_does_not_launch_twice(self):
        class CrashAfterLaunch(FakeProcesses):
            def launch(self, attempt, lock_fd):
                super().launch(attempt, lock_fd)
                raise SimulatedCrash
        processes = CrashAfterLaunch(lambda attempt, now: Observation(now, now, 0))
        units = (TaskUnit("a", "one", ()),)
        with self.assertRaises(SimulatedCrash):
            self.runner(units, processes).run()
        resumed = self.runner(units, processes).run()
        self.assertEqual(resumed.state.status, "passed")
        self.assertEqual(len(processes.attempts), 1)

    def test_timeouts_stop_attempts_and_identical_failure_budget(self):
        cases = (
            ("tool", Limits(tool_seconds=1, heartbeat_seconds=10, poll_seconds=1),
             ((0, {"event": "tool_start", "tool_id": "verify"}),), "tool timeout: verify"),
            ("heartbeat", Limits(heartbeat_seconds=1, poll_seconds=1), (), "heartbeat timeout"),
            ("deadline", Limits(heartbeat_seconds=120, poll_seconds=40), (), "ETA deadline exceeded"),
        )
        for path, limits, events, reason in cases:
            with self.subTest(path=path):
                def script(_, now):
                    adjusted = tuple((now + offset, event) for offset, event in events)
                    return Observation(started=now, events=adjusted, alive=True)
                processes = FakeProcesses(script)
                units = (TaskUnit("a", "timed worker", (), eta_seconds=1),)
                runner = self.runner(units, processes, limits, path=path)
                result = runner.run()
                evidence = [e.data for e in runner.store.events() if e.event == "worker_failure"]
                self.assertEqual(result.state.status, "failed")
                self.assertEqual([item["reason"] for item in evidence], [reason, reason])
                self.assertEqual([item["consecutive"] for item in evidence], [1, 2])
                self.assertEqual(len(processes.stopped), 2)
                self.assertEqual(len(processes.attempts), 2)

    def test_eta_retry_growth_is_bounded_and_reason_specific(self):
        for reason, expected in (("ETA deadline exceeded", [1, 1.25, 1.5, 1.5]),
                                 ("heartbeat timeout", [1, 1, 1, 1]),
                                 ("tool timeout: verify", [1, 1, 1, 1])):
            with self.subTest(reason=reason):
                processes = FakeProcesses(lambda _, now: Observation(now, now, 124, evidence=reason))
                runner = self.runner((TaskUnit("a", "work", (), eta_seconds=100),), processes,
                                     Limits(retries=3, repeated_failures=4), path=reason.split()[0])
                runner.run()
                intents = [e.data for e in runner.store.events() if e.event == "launch_intent"]
                self.assertEqual([i["eta_multiplier"] for i in intents], expected)
                self.assertEqual([i["deadline_seconds"] for i in intents],
                                 [runner.policy.deadline_seconds(100 * x) for x in expected])

    def test_runner_requests_explicit_approval_by_default(self):
        processes = FakeProcesses(lambda _, now: Observation(now, now, 0))
        runner = self.runner((TaskUnit("a", "work", ()),), processes)
        runner.approvals.preference(scope="local", action="allow", rule="auto", actor="owner")
        data = dict(request_id="approval", scope="local", reason="consent", attempt_id="attempt")
        runner._request(data)
        self.assertEqual(runner.approvals.decide("approval").action, "hold")
        data["request_id"] = "automatic"
        runner._request(data, explicit=False)
        self.assertEqual(runner.approvals.decide("automatic").action, "allow")

    def test_low_memory_retries_recheck_and_exhaust(self):
        for recover in (True, False):
            with self.subTest(recover=recover):
                self.meminfo.write_text("MemAvailable: 1 kB\n")
                processes = FakeProcesses(lambda _, now: Observation(now, now, 0))
                runner = self.runner((TaskUnit("a", "work", ()),), processes,
                                     Limits(retries=2, poll_seconds=0.1), path=str(recover))
                delays = []
                def sleep(seconds):
                    delays.append(seconds)
                    processes.advance(seconds)
                    if recover:
                        self.meminfo.write_text("MemAvailable: 8000000 kB\n")
                runner.sleep = sleep
                result = runner.run()
                self.assertEqual(result.state.status, "passed" if recover else "failed")
                self.assertEqual(delays, [0.1] if recover else [0.1, 0.2])
                self.assertEqual(len(processes.attempts), int(recover))

    def test_local_supervisor_applies_a_tool_timeout(self):
        argv = worker("""
import json
import time
print(json.dumps({"event": "tool_start", "tool": "check", "tool_id": "test-id"}), flush=True)
time.sleep(10)
""")
        units = (TaskUnit("a", "do not run an overdue tool", ()),)
        runner = Runner(self.repo, self.root / "tool", PlanManifest(self.goal, units, RULES),
                        "tool", LocalProcesses(argv), lambda *_: Verification(True, "passed"),
                        limits=Limits(tool_seconds=0.15, retries=0, poll_seconds=0.25),
                        meminfo=self.meminfo)
        self.assertEqual(runner.run().state.status, "failed")
        evidence = [e.data["reason"] for e in runner.store.events() if e.event == "worker_failure"]
        self.assertEqual(evidence, ["tool timeout: check"])

    def test_bounded_autofix_and_unowned_move_isolated(self):
        def script(attempt, now):
            if attempt.unit.unit_id == "a":
                source = ("def okay(): return 1\n" if "Resolve prior local failure" in attempt.prompt
                          else "broken =\n")
                (attempt.checkout / "file.py").write_text(source)
            elif attempt.unit.unit_id == "b":
                (attempt.checkout / "file.py").rename(attempt.checkout / "moved.py")
            else:
                (attempt.checkout / "independent.txt").write_text("ok")
            return Observation(now, now, 0)
        units = (TaskUnit("a", "fix syntax", ("file.py",), contracts=(ContractSpec("file.py", ("okay",)),)),
                 TaskUnit("b", "invalid move", ("moved.py",)),
                 TaskUnit("c", "must skip", (), depends_on=("b",)),
                 TaskUnit("d", "independent", ("independent.txt",)))
        processes = FakeProcesses(script)
        runner = self.runner(units, processes)
        result = runner.run()
        self.assertEqual(result.state.status, "blocked")
        self.assertEqual(result.state.unit_statuses, {
            "a": "passed", "b": "blocked_contract_mismatch", "c": "skipped", "d": "passed",
        })
        self.assertEqual([attempt.unit.unit_id for attempt in processes.attempts].count("a"), 2)
        self.assertEqual([attempt.unit.unit_id for attempt in processes.attempts].count("b"), 2)
        self.assertIn("def okay", git(result.integration_repo, "show", f"{result.commit}:file.py"))
        self.assertIn("independent.txt", git(result.integration_repo, "ls-tree", "--name-only", result.commit))
        self.assertNotIn("moved.py", git(result.integration_repo, "ls-tree", "--name-only", result.commit))

    def test_r8_can_integrate_independently_verified_partial_work(self):
        def script(attempt, now):
            (attempt.checkout / "file.py").write_text("draft = \n")
            (attempt.checkout / "partial.py").write_text("def part(): return 42\n")
            event = {"event": "blocked_contract_mismatch", "reason": "missing dependency",
                     "partial_paths": ["partial.py"]}
            return Observation(now, now, 0, ((now, event),))
        unit = TaskUnit("a", "independent partial", ("file.py", "partial.py"),
                        contracts=(ContractSpec("file.py", ("full",)),
                                   ContractSpec("partial.py", ("part",))))
        processes = FakeProcesses(script)
        runner = self.runner((unit,), processes)
        def verify_partial(checkout, _, checked_unit, paths):
            self.assertEqual(checked_unit.unit_id, unit.unit_id)
            self.assertEqual(paths, ("partial.py",))
            self.assertEqual((checkout / "file.py").read_text(), "VALUE = 0\n")
            return Verification((checkout / "partial.py").is_file(), "independent partial passes")
        runner.verify_partial = verify_partial
        result = runner.run()
        self.assertEqual(result.state.unit_statuses["a"], "blocked_contract_mismatch")
        self.assertIn("def part", git(result.integration_repo, "show", f"{result.commit}:partial.py"))
        self.assertTrue(any(event.event == "partial_integrated" for event in runner.store.events()))

    def test_missing_memory_and_eta_block_dispatch_with_evidence(self):
        self.meminfo.write_text("missing\n")
        processes = FakeProcesses(lambda *_: self.fail("unexpected dispatch"))
        units = (TaskUnit("a", "cold ETA", (), model="unknown"), TaskUnit("b", "no memory data", ()))
        runner = self.runner(units, processes)
        self.assertEqual(runner.run().state.status, "failed")
        self.assertEqual([e.event for e in runner.store.events()][:2], ["missing_eta", "admission_blocked"])

    def test_unit_verify_commands_and_legacy_omission(self):
        for name, command, expected in (("pass", "echo command-out; echo command-err >&2", "passed"),
                                        ("fail", "echo bad >&2; exit 2", "blocked"),
                                        ("legacy", None, "passed")):
            with self.subTest(name=name):
                def execute(attempt, now):
                    (attempt.checkout / "file.py").write_text("VALUE = 1\n")
                    return Observation(now, now, 0)
                runner = self.runner((TaskUnit("a", "work", ("file.py",), verify_cmd=command),),
                                     FakeProcesses(execute), limits=Limits(autofixes=0), path=name)
                self.assertEqual(runner.run().state.status, expected)
                events = tuple(runner.store.events())
                evidence = " ".join(str(e.data) for e in events)
                if name == "pass":
                    self.assertIn("command-out", evidence)
                    self.assertIn("command-err", evidence)
                elif name == "fail":
                    self.assertIn("bad", evidence)
                else:
                    self.assertIn("Python contracts passed", evidence)

    def test_integration_repair_and_resume(self):
        for repair_succeeds in (True, False):
            with self.subTest(repair_succeeds=repair_succeeds):
                def execute(attempt, now):
                    if attempt.unit.unit_id == "integration-fix":
                        self.assertIn("acceptance failed", attempt.prompt)
                        self.assertEqual(attempt.unit.write_files, ("file.py",))
                        (attempt.checkout / "file.py").write_text("VALUE = 2\n" if repair_succeeds else "VALUE = 3\n")
                    else:
                        (attempt.checkout / "file.py").write_text("VALUE = 1\n")
                    return Observation(now, now, 0)
                processes = FakeProcesses(execute)
                verify = lambda checkout, _: Verification(
                    (checkout / "file.py").read_text() == "VALUE = 2\n", "acceptance failed")
                runner = self.runner((TaskUnit("a", "work", ("file.py",)),), processes,
                                     path="repair" + str(repair_succeeds), verify=verify)
                result = runner.run()
                self.assertEqual(result.state.status, "passed" if repair_succeeds else "failed")
                self.assertEqual(result.state.unit_statuses["a"], "passed")
                events = tuple(runner.store.events())
                self.assertEqual(sum(e.event == "integration_fix_intent" for e in events), 1)
                self.assertTrue(any(e.event == "final_acceptance_failed" and
                                    e.data["evidence"] == "acceptance failed" for e in events))
                self.assertEqual(runner.run().state.status, result.state.status)
                self.assertEqual(len(processes.attempts), 2)

    def test_stale_read_slice_on_dependent_launch(self):
        def execute(attempt, now):
            if attempt.unit.unit_id == "a":
                (attempt.checkout / "file.py").write_text("short\n")
            else:
                self.assertIn("range unavailable; current full file", attempt.prompt)
                self.assertIn("short", attempt.prompt)
            return Observation(now, now, 0)
        units = (TaskUnit("a", "change", ("file.py",)),
                 TaskUnit("b", "read", (), read_files=(FileSlice("file.py", 10, 20),),
                          depends_on=("a",)))
        self.assertEqual(self.runner(units, FakeProcesses(execute)).run().state.status, "passed")

    def test_resume_interrupted_repair_uses_same_attempt(self):
        class CrashRepair(FakeProcesses):
            def launch(self, attempt, lock_fd):
                if attempt.unit.unit_id == "integration-fix":
                    raise SimulatedCrash
                super().launch(attempt, lock_fd)
        def execute(attempt, now):
            (attempt.checkout / "file.py").write_text("VALUE = 2\n" if
                attempt.unit.unit_id == "integration-fix" else "VALUE = 1\n")
            return Observation(now, now, 0)
        units = (TaskUnit("a", "work", ("file.py",)),)
        verify = lambda checkout, _: Verification((checkout / "file.py").read_text() == "VALUE = 2\n", "bad")
        runner = self.runner(units, CrashRepair(execute), verify=verify)
        with self.assertRaises(SimulatedCrash):
            runner.run()
        processes = FakeProcesses(execute)
        resumed = self.runner(units, processes, verify=verify)
        self.assertEqual(resumed.run().state.status, "passed")
        self.assertEqual(sum(e.event == "integration_fix_intent" for e in resumed.store.events()), 1)
        self.assertEqual(len(processes.attempts), 1)

    def test_final_verification_failure_is_durable(self):
        processes = FakeProcesses(lambda _, now: Observation(now, now, 0))
        units = (TaskUnit("a", "viable", ()),)
        runner = self.runner(units, processes, verify=lambda *_: Verification(False, "behavior failed"))
        self.assertEqual(runner.run().state.status, "failed")
        self.assertEqual(tuple(runner.store.events())[-1].data["evidence"], "behavior failed")
        self.assertEqual(runner.run().state.status, "failed")
        self.assertEqual(len(processes.attempts), 1)
