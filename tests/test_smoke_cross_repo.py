import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_flow.approvals import Approvals
from agent_flow.manager import run_goal
from agent_flow.records import Records
from agent_flow.runner import Limits, LocalGit, LocalProcesses, Verification
from agent_flow.schema import ContractSpec, FileSlice, Goal, PlanManifest, TaskUnit
from agent_flow.state import StateStore


RULES = ("Owned paths only", "Local execution only", "Verify contracts")


def git(repo, *args):
    env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Smoke", "-c", "user.email=smoke@localhost",
         "-c", "core.hooksPath=/dev/null", *args], env=env, text=True, stderr=subprocess.PIPE,
    ).strip()


def create_repo(root, name, files):
    repo = root / name
    repo.mkdir()
    git(repo, "init", "--quiet", "--template=", "-b", "main")
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", ".")
    git(repo, "commit", "--quiet", "-m", "pinned")
    return repo


def worker(code):
    return [sys.executable, "-c", code]


class SimulatedCrash(BaseException):
    pass


class CrashAfterUpdate(LocalGit):
    def update(self, repo, before, after):
        super().update(repo, before, after)
        raise SimulatedCrash()


class CrossRepoSmoke(unittest.TestCase):
    def test_two_disposable_repositories(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            meminfo = root / "meminfo"
            meminfo.write_text("MemAvailable: 16000000 kB\n")
            self.merge_all(root, meminfo)
            self.pick_best(root, meminfo)

    def merge_all(self, root, meminfo):
        repo = create_repo(root, "flat", {
            "shared.py": "# pinned\n",
            "notes.txt": "first\nexact slice\n",
            "AGENTS.md": "ignored inherited project configuration\n",
            ".codex/config.toml": "ignored project settings\n",
            ".gitignore": "private.txt\n",
        })
        (repo / "private.txt").write_text("untracked")
        base = git(repo, "rev-parse", "HEAD")
        goal = Goal("flat-goal", "Build the flat project", ("all three functions work",))
        first = TaskUnit("a-first", "first write", ("shared.py",),
                         (FileSlice("notes.txt", 2, 2),), (ContractSpec("shared.py", ("first",)),))
        second = TaskUnit("b-overlap", "overlapping write", ("shared.py",),
                          contracts=(ContractSpec("shared.py", ("second",)),))
        boundary = TaskUnit("c-boundary", "request a scoped action", ("boundary.py",))
        dependent = TaskUnit("d-dependent", "dependent write", ("dependent.py",),
                             depends_on=("a-first", "b-overlap", "c-boundary"))
        independent = TaskUnit("e-independent", "independent work", ("other.txt",))
        plan = PlanManifest(goal, (dependent, independent, second, first, boundary), RULES)
        run = root / "flat-run"
        records = Records(run / "records.sqlite")
        approvals = Approvals(run / "approvals.sqlite")

        def command(attempt):
            code = """
import json, os, pathlib, sys
p = pathlib.Path
prompt = sys.stdin.read()
assert not p("AGENTS.md").exists()
assert not p(".codex/config.toml").exists()
assert not p("private.txt").exists()
assert not p(os.environ["CODEX_HOME"]).joinpath("config.toml").exists()
assert not list(p(os.environ["CODEX_HOME"]).iterdir())
assert "GITHUB_TOKEN" not in os.environ
assert os.environ["HOME"] == os.environ["CODEX_HOME"]
"""
            scripts = {
                "a-first": '''
assert "exact slice" in prompt and "first\\nexact slice" not in prompt
p("shared.py").write_text("def first(): return 1\\n")
print(json.dumps({"event": "plan_deviation", "reason": "local rewrite"}))
''',
                "b-overlap": '''
source = p("shared.py").read_text()
assert "def first" in source
p("shared.py").write_text(source + "def second(): return 2\\n")
''',
                "c-boundary": '''
if "Approval receipt" not in prompt:
    print(json.dumps({"event": "boundary", "scope": "spend:test-only", "reason": "test boundary"}), flush=True)
    raise SystemExit(5)
p("boundary.py").write_text("APPROVED = True\\n")
''',
                "d-dependent": '''
assert p("boundary.py").is_file() and "def second" in p("shared.py").read_text()
p("dependent.py").write_text("def dependent(): return 3\\n")
''',
                "e-independent": 'p("other.txt").write_text("independent")',
            }
            return worker(code + "\n" + scripts[attempt.unit.unit_id])

        def verify(checkout, _):
            namespace = {}
            for file in ("shared.py", "boundary.py", "dependent.py"):
                exec((checkout / file).read_text(), namespace)
            return Verification(
                namespace["first"]() + namespace["second"]() == namespace["dependent"]()
                and namespace["APPROVED"] and (checkout / "other.txt").read_text() == "independent",
                "flat behavioral checks",
            )

        def execute(adapter=None):
            return run_goal(repo, run, "flat-run", goal, planner=plan,
                            processes=LocalProcesses(command), verify=verify, git=adapter,
                            records=records, approvals=approvals, meminfo=meminfo,
                            limits=Limits(poll_seconds=0.01))

        with self.assertRaises(SimulatedCrash):
            execute(CrashAfterUpdate())
        store = StateStore(run / "state.json")
        self.assertEqual(tuple(store.events())[-1].event, "merge_intent")
        held = execute()
        self.assertEqual(held.run.state.status, "escalated")
        self.assertEqual(held.run.state.unit_statuses, {
            "a-first": "passed", "b-overlap": "passed", "c-boundary": "escalated",
            "d-dependent": "pending", "e-independent": "passed",
        })
        sequence = held.run.state.event_sequence
        self.assertEqual(execute().run.state.event_sequence, sequence)
        request, = approvals.requests()
        approval_id = request["request_id"]
        self.assertEqual(approvals.decide(approval_id).reason, "pending")
        approvals.respond(approval_id, allow=True, actor="smoke-user")
        accepted = execute()
        self.assertEqual(accepted.run.state.status, "passed")
        self.assertEqual(accepted.run.state, store.resume())
        events = tuple(store.events())
        integrated = [event.unit_id for event in events if event.event == "integrated"]
        self.assertEqual(integrated, ["a-first", "b-overlap", "e-independent", "c-boundary", "d-dependent"])
        self.assertEqual(len(records.items("journal")), len(events))
        self.assertEqual(execute().record_ids, accepted.record_ids)
        self.assertIn("def dependent", git(accepted.run.integration_repo, "show",
                                           f"{accepted.run.commit}:dependent.py"))
        self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertEqual((repo / "private.txt").read_text(), "untracked")

    def pick_best(self, root, meminfo):
        repo = create_repo(root, "src-layout", {
            "src/pkg/__init__.py": "",
            "src/pkg/feature.py": "VALUE = 0\n",
            "tests/test_feature.py": "from pkg import feature\n",
        })
        base = git(repo, "rev-parse", "HEAD")
        goal = Goal("pick-goal", "Choose an implementation", ("value is positive",))
        units = tuple(TaskUnit(name, "provide a positive value", ("src/pkg/feature.py",))
                      for name in ("z-other", "a-winner"))
        plan = PlanManifest(goal, units, RULES, "pick_best")

        def command(attempt):
            value = 1 if attempt.unit.unit_id == "a-winner" else 2
            return worker(f"from pathlib import Path; Path('src/pkg/feature.py').write_text('VALUE = {value}\\n')")

        def verify(checkout, _):
            namespace = {}
            exec((checkout / "src/pkg/feature.py").read_text(), namespace)
            return Verification(namespace["VALUE"] > 0, "same common criterion", score=1)

        result = run_goal(repo, root / "pick-run", "pick-run", goal, planner=lambda *_: plan,
                          processes=LocalProcesses(command), verify=verify, meminfo=meminfo,
                          limits=Limits(poll_seconds=0.01))
        self.assertEqual(result.run.state.status, "passed")
        self.assertEqual(result.run.winner, "a-winner")
        events = tuple(StateStore(root / "pick-run" / "state.json").events())
        candidates = {event.unit_id: event.data for event in events if event.event == "candidate_ready"}
        self.assertEqual(set(candidates), {"a-winner", "z-other"})
        self.assertTrue(all(candidate["base"] == base for candidate in candidates.values()))
        tree = result.run.integration_repo
        self.assertEqual(git(tree, "show", f"{result.run.commit}:src/pkg/feature.py"), "VALUE = 1")
        self.assertEqual(git(tree, "show", f"{candidates['z-other']['candidate']}:src/pkg/feature.py"),
                         "VALUE = 2")
        self.assertEqual(git(tree, "rev-list", result.run.commit, f"^{base}"), result.run.commit)
        self.assertEqual(git(repo, "rev-parse", "HEAD"), base)
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertEqual(len(result.record_ids), len(events))
