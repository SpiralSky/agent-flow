"""Local scheduling, Git integration, and level-triggered recovery."""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Protocol

from ._worker import atomic_json, identity, timeout_reason, track_tool
from .approvals import Approvals
from .harness import (MEMORY_KIB, build_codex_home, build_prompt, check_admission,
                      check_contracts, detect_write_conflicts, worker_environment)
from .records import stable_id
from .schema import DecisionPolicy, PlanManifest, RunState, TaskUnit, ValidationError, require_repo_path
from .seeds import WORKER_SEEDS, eta_prior_seconds, worker_seed
from .state import StateStore


@dataclass(frozen=True)
class Verification:
    passed: bool
    evidence: str
    score: float = 0

    def __post_init__(self):
        if type(self.passed) is not bool or not isinstance(self.evidence, str) or not math.isfinite(self.score):
            raise ValidationError("verification requires a result, evidence, and finite score")


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    unit: TaskUnit
    directory: Path
    base: str
    prompt: str
    environment: dict[str, str]
    deadline_seconds: float
    heartbeat_seconds: float
    tool_seconds: float
    path_overridden: bool = False

    @property
    def checkout(self):
        return self.directory / "checkout"


@dataclass(frozen=True)
class Observation:
    started: float | None = None
    finished: float | None = None
    exit_code: int | None = None
    events: tuple[tuple[float, dict], ...] = ()
    alive: bool = False
    evidence: str = ""
    peak_rss_kib: int | None = None
    cpu_seconds: float | None = None


class Processes(Protocol):
    def launch(self, attempt: Attempt, lock_fd: int) -> None: ...
    def observe(self, directory: Path) -> Observation: ...
    def stop(self, directory: Path) -> None: ...


def _read(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


class LocalProcesses:
    """Launch an explicit argv. Stdout accepts JSON worker events and plain logs."""

    # Keep handles reapable when a new adapter in this Python process resumes
    # a run. Cross-process recovery uses only the durable supervisor state.
    children = {}

    def __init__(self, command):
        self.command = command

    def launch(self, attempt, lock_fd):
        if self.observe(attempt.directory).started is not None:
            raise RuntimeError("attempt already launched")
        argv = self.command(attempt) if callable(self.command) else self.command
        if not argv or isinstance(argv, (str, bytes)):
            raise ValidationError("worker command must be an explicit argv")
        prompt = attempt.directory / "prompt.txt"
        prompt.write_text(attempt.prompt, encoding="utf-8")
        atomic_json(attempt.directory / "timeouts.json", {
            "eta": attempt.deadline_seconds, "heartbeat": attempt.heartbeat_seconds,
            "tool": attempt.tool_seconds,
        })
        process = subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).with_name("_worker.py").resolve()),
             str(attempt.directory), str(lock_fd), *argv],
            env=attempt.environment, cwd=attempt.checkout, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            umask=0o077, pass_fds=(lock_fd,),
        )
        self.children[attempt.directory] = process
        deadline = time.monotonic() + 5
        while process.poll() is None and not (attempt.directory / "process.json").exists():
            if time.monotonic() >= deadline:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise RuntimeError("worker supervisor registration timed out")
            time.sleep(0.005)
        if not (attempt.directory / "process.json").exists():
            raise RuntimeError("worker supervisor exited before registration")

    @staticmethod
    def _live(process):
        if process is None:
            return False
        found = identity(process["pid"])
        return found is not None and found[:2] == process["identity"] and found[2] not in {"Z", "X"}

    def observe(self, directory):
        child = self.children.get(directory)
        if child and child.poll() is not None:
            self.children.pop(directory)
        process = _read(directory / "process.json")
        alive = self._live(process)
        result = _read(directory / "result.json")
        events = []
        try:
            with (directory / "worker.log").open(encoding="utf-8") as stream:
                for line in stream:
                    if not line.endswith("\n"):
                        break
                    when, content = json.loads(line)
                    try:
                        value = json.loads(content)
                    except ValueError:
                        value = {}
                    events.append((when, value if isinstance(value, dict) else {}))
        except FileNotFoundError:
            pass
        return Observation(
            started=process["started"] if process is not None else None,
            finished=result["finished"] if result is not None else None,
            exit_code=result["code"] if result is not None else None,
            events=tuple(events), alive=alive,
            evidence=(result.get("error") or "") if result is not None else "",
            peak_rss_kib=result.get("peak_rss_kib") if result is not None else None,
            cpu_seconds=result.get("cpu_seconds") if result is not None else None,
        )

    def stop(self, directory):
        process = _read(directory / "process.json")
        if self._live(process):
            try:
                os.killpg(process["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass
        child = self.children.pop(directory, None)
        if child is not None:
            child.wait(timeout=5)


class GitError(RuntimeError):
    pass


class Git(Protocol):
    accepted_ref: str

    def pin(self, repo: Path) -> str: ...
    def initialize(self, repo: Path, base: str) -> None: ...
    def prepare(self, source: Path, target: Path, base: str) -> None: ...
    def revision(self, repo: Path, rev="HEAD") -> str: ...
    def exclude(self, repo: Path, base: str) -> None: ...
    def snapshot(self, repo: Path, base: str, owned: tuple[str, ...], *, include=None) -> str: ...
    def changes(self, repo: Path, before: str, after: str) -> tuple[str, ...]: ...
    def import_commit(self, repo: Path, worker: Path, commit: str) -> None: ...
    def merge(self, repo: Path, current: str, candidate: str) -> str: ...
    def update(self, repo: Path, before: str, after: str) -> None: ...


def _alternate_git_dir(repo):
    repo = Path(repo).resolve()
    dotgit = repo / ".git"
    alternate = repo / ".local" / "git"
    if (not dotgit.exists() or (dotgit.is_dir() and not any(dotgit.iterdir()))) and alternate.is_dir():
        return alternate
    return None


def _git_layout_args(repo):
    alternate = _alternate_git_dir(repo)
    return ["--git-dir", str(alternate), "--work-tree", str(Path(repo).resolve())] if alternate else []


def _dirty_status(status, repo):
    if not _alternate_git_dir(repo):
        return bool(status)
    return any(entry and not entry.startswith(b"?? .local/git/") for entry in status.split(b"\0"))


class LocalGit:
    """Use standalone local clones and publish via a compare-and-swap ref."""

    accepted_ref = "refs/heads/agent-flow-accepted"
    excluded = {".agents", ".aws", ".claude", ".codex", ".steward",
                "agents.md", "claude.md", ".mcp.json", ".env"}

    def __init__(self, *, timeout=30):
        self.timeout = timeout

    def _git(self, repo, *args, allowed=(0,), env=None, data=None):
        child_env = {"PATH": os.defpath, "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
                     "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
                     "GIT_ALLOW_PROTOCOL": "file", "GIT_AUTHOR_NAME": "agent-flow",
                     "GIT_AUTHOR_EMAIL": "agent-flow@localhost", "GIT_COMMITTER_NAME": "agent-flow",
                     "GIT_COMMITTER_EMAIL": "agent-flow@localhost", **(env or {})}
        try:
            process = subprocess.run(
                ["git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                 "-c", "commit.gpgsign=false", "-c", "core.attributesFile=/dev/null",
                 "-C", str(repo), *_git_layout_args(repo), *args], input=data, capture_output=True, env=child_env,
                timeout=self.timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError(f"git {args[0]}: {exc}") from exc
        if process.returncode not in allowed:
            detail = (process.stderr or process.stdout).decode(errors="replace").strip()
            raise GitError(f"git {args[0]}: {detail or process.returncode}")
        return process

    def revision(self, repo, rev="HEAD"):
        return self._git(repo, "rev-parse", "--verify", rev).stdout.decode().strip()

    def root_commit(self, repo):
        roots = self._git(repo, "rev-list", "--max-parents=0", "HEAD").stdout.decode().splitlines()
        if not roots:
            raise GitError("repository has no root commit")
        return min(roots)

    def pin(self, repo):
        root = self._git(repo, "rev-parse", "--show-toplevel").stdout.decode().strip()
        if Path(root).resolve() != repo:
            raise ValidationError("expected the root of a Git checkout")
        head = self.revision(repo, "HEAD^{commit}")
        status = self._git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
        if _dirty_status(status, repo) or self.revision(repo, "HEAD^{commit}") != head:
            raise ValidationError("caller checkout must be clean and stable before pinning")
        return head

    def export_head(self, source: Path, target: Path) -> None:
        """Export the committed HEAD tree without using the source index."""
        self._git(target.parent, "clone", "--quiet", "--depth=1", "--single-branch",
                  "--no-tags", "--template=", (_alternate_git_dir(source) or source).resolve().as_uri(), str(target))
        shutil.rmtree(target / ".git")

    def prepare(self, source, target, base):
        if target.exists():
            raise FileExistsError(target)
        self._git(target.parent, "clone", "--quiet", "--local", "--no-hardlinks", "--dissociate",
                  "--no-checkout", "--template=", str(_alternate_git_dir(source) or source), str(target))
        self._git(target, "remote", "remove", "origin")
        self._git(target, "checkout", "--quiet", "--detach", base)

    @classmethod
    def _excluded(cls, path):
        return any(part.casefold() in cls.excluded or part.casefold().startswith(".env.")
                   for part in Path(path).parts)

    def _excluded_paths(self, repo, base):
        files = self._git(repo, "ls-tree", "-r", "--name-only", "-z", base).stdout.split(b"\0")
        return tuple(name for path in filter(None, files) if self._excluded(name := os.fsdecode(path)))

    def exclude(self, repo, base):
        excluded = self._excluded_paths(repo, base)
        for name in excluded:
            (repo / name).unlink(missing_ok=True)
        if excluded:
            self._git(repo, "update-index", "--skip-worktree", "--", *excluded)
        # Worker-side Git commands also inherit the isolated HOME.
        self._git(repo, "config", "core.hooksPath", "/dev/null")

    def snapshot(self, repo, base, owned, *, include=None):
        """Capture actual filesystem changes, independent of a worker's Git index."""
        excluded = self._excluded_paths(repo, base)
        for name in excluded:
            target = repo / name
            if target.exists() or target.is_symlink():
                raise ValidationError(f"worker wrote an excluded path: {name}")
        with tempfile.TemporaryDirectory(dir=repo.parent, prefix="index-") as temp:
            env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
            self._git(repo, "read-tree", base, env=env)
            ignored = self._git(repo, "ls-files", "--others", "--ignored", "--exclude-standard",
                                "-z", env=env).stdout.split(b"\0")
            for path in filter(None, ignored):
                name = os.fsdecode(path)
                if self._excluded(name):
                    raise ValidationError(f"worker wrote an excluded path: {name}")
            self._git(repo, "add", "-A", "--", ".", env=env)
            for name in excluded:
                entry = self._git(repo, "ls-tree", "-z", base, "--", name).stdout
                mode, _, blob = entry.split(b"\t", 1)[0].decode().split()
                self._git(repo, "update-index", "--add", "--cacheinfo",
                          mode, blob, name, env=env)
            raw = self._git(repo, "diff", "--cached", "--no-renames", "--raw",
                            "-z", base, env=env).stdout.split(b"\0")
            changes = {}
            for entry, path_bytes in zip(raw[::2], raw[1::2]):
                path = os.fsdecode(path_bytes)
                require_repo_path(path)
                if path not in owned:
                    raise ValidationError(f"worker changed an unowned path: {path}")
                target = repo / path
                mode = entry.split()[1]
                if (self._excluded(path) or mode in (b"120000", b"160000")
                        or not target.parent.resolve().is_relative_to(repo)):
                    raise ValidationError(f"worker wrote an excluded path, link, or checkout escape: {path}")
                changes[path] = mode
            if include is not None:
                if not set(include).intersection(changes):
                    raise ValidationError("partial work has no changes in its declared paths")
                discard = sorted(changes.keys() - set(include))
                if discard:
                    self._git(repo, "reset", "--quiet", base, "--", *discard, env=env)
            tree = self._git(repo, "write-tree", env=env).stdout.decode().strip()
        if tree == self.revision(repo, f"{base}^{{tree}}"):
            return base
        return self._commit(repo, tree, (base,), "agent-flow worker result")

    def changes(self, repo, before, after):
        output = self._git(repo, "diff", "--no-renames", "--name-only", "-z", before, after).stdout
        return tuple(os.fsdecode(path) for path in output.split(b"\0") if path)

    def _commit(self, repo, tree, parents, message):
        args = [arg for parent in parents for arg in ("-p", parent)]
        dates = {"GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
                 "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
        return self._git(repo, "commit-tree", tree, *args, "-m", message, env=dates).stdout.decode().strip()

    def import_commit(self, repo, worker, commit):
        self._git(repo, "fetch", "--no-tags", "--no-write-fetch-head", str(worker), commit)

    def merge(self, repo, current, candidate):
        if self._git(repo, "merge-base", "--is-ancestor", candidate, current,
                     allowed=(0, 1)).returncode == 0:
            return current
        if self._git(repo, "merge-base", "--is-ancestor", current, candidate,
                     allowed=(0, 1)).returncode == 0:
            return candidate
        tree = self._git(repo, "merge-tree", "--write-tree", current, candidate).stdout.decode().strip()
        return self._commit(repo, tree, (current, candidate), "agent-flow integration")

    def update(self, repo, before, after):
        self._git(repo, "update-ref", self.accepted_ref, after, before)

    def initialize(self, repo, base):
        self._git(repo, "update-ref", self.accepted_ref, base)


@dataclass(frozen=True)
class Limits:
    heartbeat_seconds: float = 60
    tool_seconds: float = 180
    repeated_failures: int = 2
    retries: int = 2
    autofixes: int = 1
    heavy_kib: int = MEMORY_KIB["heavy"]
    poll_seconds: float = 0.05

    def __post_init__(self):
        if (any(not math.isfinite(value) or value <= 0 for value in
                (self.heartbeat_seconds, self.tool_seconds, self.poll_seconds))
                or any(type(value) is not int or value < 0 for value in
                       (self.retries, self.autofixes))
                or type(self.repeated_failures) is not int or self.repeated_failures < 1
                or type(self.heavy_kib) is not int
                or not MEMORY_KIB["heavy"] <= self.heavy_kib <= 2 * MEMORY_KIB["heavy"]):
            raise ValidationError("invalid runner limits")


@dataclass(frozen=True)
class RunResult:
    state: RunState
    commit: str
    integration_repo: Path
    winner: str | None = None


Verifier = Callable[[Path, PlanManifest], Verification]
_FAILED = {"failed", "blocked_contract_mismatch", "skipped"}
_TERMINAL = _FAILED | {"passed"}


def _topological(units):
    remaining = {unit.unit_id: unit for unit in units}
    result = []
    while remaining:
        key = min(key for key, unit in remaining.items()
                  if not (set(unit.depends_on) & remaining.keys()))
        result.append(remaining.pop(key))
    return tuple(result)


_ETA_SCALE_UNSET = object()


class Runner:
    def __init__(self, repo, run_dir, manifest: PlanManifest, run_id: str, processes: Processes,
                 verify: Verifier, *, git: Git | None = None, policy: DecisionPolicy | None = None,
                 approvals: Approvals | None = None, limits=Limits(), meminfo="/proc/meminfo",
                 clock=time.monotonic, sleep=time.sleep, launcher_path=os.defpath,
                 run_context=None, verify_partial=None, worker_model=None, worker_effort=None,
                 eta_calibrator=None, eta_scale=_ETA_SCALE_UNSET,
                 extra_env: dict[str, str] | None = None):
        self.repo = Path(repo).resolve(strict=True)
        self.directory = Path(run_dir).resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.integration = self.directory / "integration"
        self.store = StateStore(self.directory / "state.json")
        self.approvals = approvals or Approvals(self.directory / "approvals.sqlite")
        self.manifest = PlanManifest.from_json(manifest.to_json())
        self.run_id = run_id
        self.processes = processes
        self.verify = verify
        self.verify_partial = verify_partial
        self.git = LocalGit() if git is None else git
        self.eta_calibrator = eta_calibrator if eta_scale is _ETA_SCALE_UNSET else eta_scale
        try:
            root_commit = getattr(self.git, "root_commit", None)
            self.repository_id = root_commit(self.repo) if callable(root_commit) else None
        except (GitError, OSError, ValueError):
            self.repository_id = None
        self.policy = policy or DecisionPolicy(manifest.goal.tradeoff)
        if self.policy.tradeoff != manifest.goal.tradeoff:
            raise ValidationError("execution policy tradeoff disagrees with the goal")
        self.limits = limits
        self.meminfo = meminfo
        self.clock = clock
        self.sleep = sleep
        self.launcher_path = launcher_path
        if extra_env is not None and (not isinstance(extra_env, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in extra_env.items())):
            raise ValidationError("extra_env must be a mapping of strings to strings")
        self.extra_env = None if extra_env is None else dict(extra_env)
        self.worker_overrides = {key: value for key, value in
                                 (("model", worker_model), ("effort", worker_effort))
                                 if value is not None}
        units = tuple(self._profile(unit) for unit in manifest.units)
        if self.worker_overrides:
            units = tuple(replace(unit, **self.worker_overrides) for unit in units)
        self.order = _topological(units)
        self.etas = {unit.unit_id: eta_prior_seconds(unit) for unit in self.order}
        self.run_context = {} if run_context is None else run_context

    def _profile(self, unit):
        if unit.model is not None:
            return unit
        dense = (unit.tags.get("complexity") in {"high", "dense"}
                 or unit.tags.get("domain") in {"math", "trees", "multi-invariant"})
        if dense or unit.tags.get("domain") == "exploratory":
            seed = WORKER_SEEDS[1] if dense else WORKER_SEEDS[3]
            return replace(unit, model=seed.model)
        return replace(unit, model=self.policy.model,
                       effort=self.policy.effort if unit.effort == "low" else unit.effort)

    @contextmanager
    def _lock(self):
        # The registering supervisor inherits the descriptor. Closing it in the
        # runner cannot let a restart race an unregistered child.
        with (self.directory / "runner.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield lock.fileno()

    @staticmethod
    def _install(source, target, base, git):
        with tempfile.TemporaryDirectory(dir=target.parent, prefix="prepare-") as temp:
            checkout = Path(temp) / "repo"
            git.prepare(source, checkout, base)
            checkout.rename(target)

    def _setup(self):
        plan_path = self.directory / "plan.json"
        saved = _read(plan_path)
        identity_data = {"run_id": self.run_id, "repo": str(self.repo),
                         "manifest": self.manifest.to_dict(), "policy": self.policy.to_dict(),
                         "limits": vars(self.limits), "context": self.run_context,
                         "partial_verification": self.verify_partial is not None}
        if saved is not None and self.extra_env is None:
            self.extra_env = saved.get("extra_env")
        if self.extra_env is not None:
            identity_data["extra_env"] = self.extra_env
        if self.worker_overrides:
            identity_data["worker_overrides"] = self.worker_overrides
        if saved is None:
            base = self.git.pin(self.repo)
            atomic_json(plan_path, {**identity_data, "base": base})
        else:
            base = saved["base"]
            frozen_saved = {k: v for k, v in saved.items() if k not in {"limits", "worker_overrides"}}
            frozen_current = {k: v for k, v in identity_data.items() if k not in {"limits", "worker_overrides"}}
            if frozen_saved != {**frozen_current, "base": base}:
                raise ValidationError("run identity, plan, and execution policy are immutable")
        initial = RunState.for_manifest(self.run_id, self.manifest)
        try:
            self.state = self.store.resume()
        except FileNotFoundError:
            self.state = self.store.initialize(initial)
        if (self.state.run_id != initial.run_id or self.state.goal_id != initial.goal_id
                or self.state.unit_statuses.keys() != initial.unit_statuses.keys()):
            raise ValidationError("run journal does not belong to the frozen plan")
        if saved is not None:
            atomic_json(plan_path, {**identity_data, "base": base})
        if not self.integration.exists():
            if self.state.event_sequence:
                raise ValidationError("journaled run has lost its integration repository")
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="integration-") as temp:
                checkout = Path(temp) / "repo"
                self.git.prepare(self.repo, checkout, base)
                self.git.initialize(checkout, base)
                checkout.rename(self.integration)
        self.base = base

    def _record(self, event, unit=None, status=None, *, run_status=None, **data):
        statuses = dict(self.state.unit_statuses)
        if status is not None:
            statuses[unit.unit_id] = status
        self.state = self.store.record(
            replace(self.state, unit_statuses=statuses, status=run_status or "running"),
            event, unit_id=unit.unit_id if unit else None,
            data={key: value if value != "" else None for key, value in data.items()},
        )

    def _current(self):
        return self.git.revision(self.integration, self.git.accepted_ref)

    def _check(self, commit, units, *, behavioral=False, partial=None):
        with tempfile.TemporaryDirectory(dir=self.directory, prefix="verify-") as temp:
            checkout = Path(temp) / "checkout"
            self.git.prepare(self.integration, checkout, commit)
            failures = tuple(failure for unit in units
                             for failure in check_contracts(checkout, unit.contracts))
            if failures:
                return Verification(False, "\n".join(f"{f.path}: {f.reason}" for f in failures))
            if not behavioral and partial is None and self.manifest.mode == "merge_all":
                evidence = []
                for unit in units:
                    if unit.verify_cmd is None:
                        continue
                    self.git.exclude(checkout, commit)
                    try:
                        result = subprocess.run(unit.verify_cmd, cwd=checkout, shell=True,
                                                capture_output=True, text=True, errors="replace",
                                                timeout=self.limits.tool_seconds,
                                                env={**os.environ, **(self.extra_env or {})})
                        output = f"{unit.unit_id}: {unit.verify_cmd} (exit {result.returncode})\n{result.stdout}{result.stderr}"
                    except subprocess.TimeoutExpired as exc:
                        def decoded(value):
                            return value.decode("utf-8", "replace") if isinstance(value, bytes) else (value or "")
                        return Verification(False, f"{unit.unit_id}: verification timed out after {exc.timeout} seconds\n"
                                            + decoded(exc.stdout) + decoded(exc.stderr))
                    evidence.append(output)
                    if result.returncode:
                        return Verification(False, "\n".join(evidence))
                if evidence:
                    return Verification(True, "\n".join(evidence))
            if behavioral or partial is not None:
                self.git.exclude(checkout, commit)
                try:
                    if partial is None:
                        outcome = self.verify(checkout, self.manifest)
                    else:
                        outcome = self.verify_partial(checkout, self.manifest, *partial)
                except Exception as exc:
                    return Verification(False, f"{type(exc).__name__}: {exc}")
                if not isinstance(outcome, Verification):
                    raise ValidationError("verifier must return Verification")
                return outcome
            return Verification(True, "Python contracts passed")

    def _attempt(self, unit, data):
        directory = self.directory / data["attempt_id"]
        directory.mkdir(mode=0o700, exist_ok=True)
        home = directory / "home"
        home.mkdir(mode=0o700, exist_ok=True)
        if not (directory / "checkout").exists():
            self._install(self.integration, directory / "checkout", data["base"], self.git)
        checkout = directory / "checkout"
        prompt_path = directory / "bound-prompt.json"
        prompt = _read(prompt_path)
        if prompt is None:
            prompt = build_prompt(checkout, unit, self.manifest.active_rules,
                                  base_prompt=data["guidance"] or "")
            atomic_json(prompt_path, prompt)
        self.git.exclude(checkout, data["base"])
        codex_home = build_codex_home(home)
        environment = worker_environment(codex_home, launcher_path=self.launcher_path)
        environment.update({"PYTHONDONTWRITEBYTECODE": "1", "GIT_ALLOW_PROTOCOL": "file",
                            "GIT_TERMINAL_PROMPT": "0"})
        if self.extra_env is not None:
            environment.update(self.extra_env)
        return Attempt(data["attempt_id"], unit, directory, data["base"], prompt, environment,
                       data["deadline_seconds"], self.limits.heartbeat_seconds, self.limits.tool_seconds,
                       self.extra_env is not None and "PATH" in self.extra_env)

    def _launch_intent(self, unit, history, *, reason="", guidance=""):
        starts = [event for event in history if event.event == "launch_intent"]
        attempt_id = stable_id("attempt", (self.run_id, unit.unit_id, len(starts) + 1))
        raw_eta = self.etas[unit.unit_id]
        multiplier = (self.eta_calibrator(self.repository_id, unit.model, unit.effort)
                      if self.eta_calibrator is not None and self.repository_id is not None else 1.0)
        if type(multiplier) not in (int, float) or not math.isfinite(multiplier) or multiplier <= 0:
            raise ValidationError("ETA calibration multiplier must be positive and finite")
        eta = raw_eta if multiplier == 1.0 else max(30.0, raw_eta * multiplier)
        eta_failures = sum(event.event == "worker_failure" and
                           event.data.get("reason") == "ETA deadline exceeded"
                           for event in history)
        growth = min(1.5, 1.0 + 0.25 * eta_failures)
        multiplier *= growth
        eta *= growth
        self._record(
            "launch_intent", unit, "running", attempt_id=attempt_id,
            base=self.base if self.manifest.mode == "pick_best" else self._current(),
            guidance=guidance, reason=reason, model=unit.model, effort=unit.effort,
            tags=json.dumps(unit.tags, sort_keys=True), repository_id=self.repository_id,
            repo_key=self.repository_id,
            raw_eta_seconds=raw_eta, eta_multiplier=multiplier, eta_seconds=eta,
            deadline_seconds=self.policy.deadline_seconds(eta),
            reserved_kib=self.limits.heavy_kib if unit.resource_class == "heavy" else MEMORY_KIB["light"],
        )

    def _fail(self, unit, history, attempt, reason, *, contract=False, elapsed=None):
        evidence = reason.replace(str(self.directory / attempt), "<attempt>")
        evidence = re.sub(r"attempt-[0-9a-f]{64}", "<attempt>", evidence)
        evidence = re.sub(r"(?:verify|conflicts|prepare)-[a-z0-9_]{8}/", "<checkout>/", evidence)
        key = stable_id("failure", " ".join(evidence.split()))
        prior = [event for event in history if event.event == "worker_failure"]
        repeated = 1
        for event in reversed(prior):
            if event.data["failure_key"] != key:
                break
            repeated += 1
        deferred = {event.data["attempt_id"] for event in history
                    if event.event == "admission_blocked" and "attempt_id" in event.data}
        attempted = [event.data["reason"] for event in history if event.event == "launch_intent"
                     and event.data["attempt_id"] not in deferred]
        autofixes = attempted.count("autofix")
        retries = attempted.count("retry")
        retry = ""
        if repeated < self.limits.repeated_failures:
            if contract and autofixes < self.limits.autofixes:
                retry = "autofix"
            elif not contract and retries < self.limits.retries:
                retry = "retry"
        self._record("worker_failure", unit, "pending" if retry else (
            "blocked_contract_mismatch" if contract else "failed"),
            attempt_id=attempt, failure_key=key, consecutive=repeated, reason=reason,
            retry=retry, elapsed_seconds=elapsed)

    def _request(self, data, explicit=True):
        return self.approvals.request(data["request_id"], scope=data["scope"], reason=data["reason"],
                                      rule="R8", actor=data["attempt_id"], explicit=explicit)

    def _worker_limits(self, observed, deadline):
        """Evaluate timeouts against event times, including a completed attempt."""
        last = observed.started
        tools = {}
        end = observed.finished if observed.finished is not None else self.clock()
        limits = {"eta": deadline, "heartbeat": self.limits.heartbeat_seconds,
                  "tool": self.limits.tool_seconds}
        for when, event in (*observed.events, (end, {})):
            reason = timeout_reason(when, observed.started, last, tools, limits)
            if reason:
                return reason
            last = when
            track_tool(tools, when, event)
        if observed.finished is not None and tools:
            return "worker exited with an unfinished tool call"
        return None

    def _collect(self, unit, history, data, observed):
        attempt_id = data["attempt_id"]
        boundary = next((event for _, event in observed.events
                         if event.get("event") in ("boundary", "blocked_contract_mismatch")), None)
        timeout = observed.evidence if observed.exit_code == 124 else None
        if timeout is None and observed.started is not None:
            timeout = self._worker_limits(observed, data["deadline_seconds"])
        elapsed = (max(0, (observed.finished if observed.finished is not None else self.clock())
                       - observed.started) if observed.started is not None else None)
        if boundary is not None:
            paths = boundary.get("partial_paths") if boundary["event"] == "blocked_contract_mismatch" else None
            partial = (self.manifest.mode == "merge_all" and self.verify_partial is not None
                       and isinstance(paths, list) and bool(paths)
                       and all(isinstance(path, str) and path in unit.write_files for path in paths))
            event_name = "boundary_intent" if boundary["event"] == "boundary" else "contract_stop_intent"
            self._record(event_name, unit, "escalated" if event_name == "boundary_intent" else "running",
                         attempt_id=attempt_id, scope=str(boundary.get("scope") or "unspecified"),
                         request_id=stable_id("approval", attempt_id),
                         reason=str(boundary.get("reason") or "R8 boundary reported"),
                         base=data["base"], partial_paths=json.dumps(sorted(set(paths))) if partial else None,
                         elapsed_seconds=elapsed)
            return True
        if timeout:
            self._record("stop_intent", unit, attempt_id=attempt_id, reason=timeout,
                         elapsed_seconds=elapsed)
            return True
        if observed.alive:
            return False
        if observed.exit_code != 0:
            evidence = observed.evidence or (
                "worker supervisor disappeared without an exit record" if observed.exit_code is None
                else f"worker exited with code {observed.exit_code}")
            reported = [event.get("reason") for _, event in observed.events if event.get("event") == "failure"]
            if reported and isinstance(reported[-1], str):
                evidence = reported[-1]
            self._fail(unit, history, attempt_id, evidence, elapsed=elapsed)
            return True

        deviations = [event for _, event in observed.events if event.get("event") == "plan_deviation"]
        self._record("capture_intent", unit, attempt_id=attempt_id, base=data["base"],
                     elapsed_seconds=elapsed, deviations=json.dumps(deviations, sort_keys=True),
                     reserved_kib=data["reserved_kib"], peak_rss_kib=observed.peak_rss_kib,
                     cpu_seconds=observed.cpu_seconds)
        return True

    def _capture(self, unit, history, data):
        checkout = self.directory / data["attempt_id"] / "checkout"
        try:
            candidate = self.git.snapshot(checkout, data["base"], unit.write_files)
            if candidate == data["base"] and unit.write_files and not unit.allow_empty:
                raise ValidationError("worker produced no changes for declared write_files")
            self.git.import_commit(self.integration, checkout, candidate)
            result = self._check(candidate, (unit,), behavioral=self.manifest.mode == "pick_best")
        except (GitError, OSError, ValueError) as exc:
            self._fail(unit, history, data["attempt_id"], str(exc), contract=True,
                       elapsed=data["elapsed_seconds"])
            return
        if not result.passed:
            if self.manifest.mode == "pick_best" and not check_contracts(checkout, unit.contracts):
                self._fail(unit, history, data["attempt_id"], result.evidence,
                           elapsed=data["elapsed_seconds"])
            else:
                self._fail(unit, history, data["attempt_id"], result.evidence, contract=True,
                           elapsed=data["elapsed_seconds"])
            return
        self._record("candidate_ready", unit, "passed" if self.manifest.mode == "pick_best" else None,
                     attempt_id=data["attempt_id"], candidate=candidate, base=data["base"],
                     elapsed_seconds=data["elapsed_seconds"], evidence=result.evidence,
                     score=result.score, deviations=data["deviations"],
                     peak_rss_kib=data["peak_rss_kib"], cpu_seconds=data["cpu_seconds"])

    def _stage_partial(self, unit, data):
        if self.verify_partial is None or not data["partial_paths"]:
            self._record("r8_contract_blocked", unit, "blocked_contract_mismatch", **data)
            return
        checkout = self.directory / data["attempt_id"] / "checkout"
        try:
            candidate = self.git.snapshot(checkout, data["base"], unit.write_files,
                                          include=tuple(json.loads(data["partial_paths"])))
            self.git.import_commit(self.integration, checkout, candidate)
        except (GitError, OSError, ValueError) as exc:
            self._record("r8_contract_blocked", unit, "blocked_contract_mismatch", **data,
                         evidence=str(exc))
            return
        self._record("partial_ready", unit, **data, candidate=candidate)

    @staticmethod
    def _partial_unit(unit, paths):
        return replace(unit, write_files=paths, contracts=tuple(
            item for item in unit.contracts if item.path in paths))

    def _merge_intent(self, unit, data, merged_units):
        current = self._current()
        partial_paths = data.get("partial_paths")
        partial = tuple(json.loads(partial_paths)) if partial_paths else ()
        try:
            actual = self.git.changes(self.integration, data["base"], data["candidate"])
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="conflicts-") as temp:
                checkout = Path(temp) / "checkout"
                self.git.prepare(self.integration, checkout, current)
                for path in actual:
                    target = checkout / path
                    if target.parent.resolve() != target.parent:
                        raise ValidationError(f"integration write traverses a symlink: {path}")
            # A three-way merge reconciles against every intervening accepted
            # change. Git refuses overlapping edits it cannot reconcile.
            after = self.git.merge(self.integration, current, data["candidate"])
            checked = self._partial_unit(unit, partial) if partial_paths else unit
            unowned = sorted(set(self.git.changes(self.integration, current, after)) - set(checked.write_files))
            if unowned:
                raise ValidationError(f"integration would write unowned paths: {', '.join(unowned)}")
            result = self._check(after, (*merged_units, checked),
                                 partial=(unit, partial) if partial_paths else None)
            if not result.passed:
                raise ValidationError(result.evidence)
        except (GitError, OSError, ValueError) as exc:
            self._record("integration_blocked", unit, "blocked_contract_mismatch",
                         candidate=data["candidate"], reason=str(exc))
            return
        self._record("merge_intent", unit, before=current, after=after,
                     candidate=data["candidate"], evidence=result.evidence,
                     partial_paths=partial_paths, reason=data.get("reason"))

    def _settle_merge(self, event):
        data = event.data
        current = self._current()
        if current == data["before"] and current != data["after"]:
            self.git.update(self.integration, current, data["after"])
        elif current != data["after"]:
            raise ValidationError("integration ref diverged from its journaled merge intent")
        if event.unit_id is None:
            self._record("winner_integrated", winner=data["winner"], commit=data["after"])
        else:
            unit = next(unit for unit in self.order if unit.unit_id == event.unit_id)
            if data["partial_paths"]:
                self._record("partial_integrated", unit, "blocked_contract_mismatch",
                             commit=data["after"], evidence=data["evidence"], reason=data["reason"],
                             partial_paths=data["partial_paths"])
            else:
                self._record("integrated", unit, "passed", commit=data["after"], evidence=data["evidence"])

    def _admission(self, unit, reserved):
        for retry in range(self.limits.retries + 1):
            admission = check_admission(unit.resource_class, meminfo=self.meminfo,
                                        heavy_kib=self.limits.heavy_kib, reserved_kib=reserved)
            if admission.admitted or reserved or retry == self.limits.retries:
                return admission
            self.sleep(min(self.limits.poll_seconds * (2 ** retry), 1.0))

    def _advance_attempt(self, unit, history, lock_fd):
        last = history[-1]
        data = last.data
        directory = self.directory / data["attempt_id"]
        if last.event == "stop_intent":
            self.processes.stop(directory)
            self._fail(unit, history, data["attempt_id"], data["reason"],
                       elapsed=data["elapsed_seconds"])
            return True
        if last.event == "contract_stop_intent":
            self.processes.stop(directory)
            self._stage_partial(unit, data)
            return True
        if last.event == "capture_intent":
            self._capture(unit, history, data)
            return True
        if last.event in {"candidate_ready", "partial_ready"}:
            return False
        observed = self.processes.observe(directory)
        if last.event == "launch_intent":
            if observed.started is None:
                try:
                    attempt = self._attempt(unit, data)
                    reserved = self._reserved(unit.unit_id)
                    try:
                        admission = self._admission(unit, reserved)
                    except (OSError, ValidationError) as exc:
                        self._record("admission_blocked", unit, "failed",
                                     attempt_id=data["attempt_id"], reason=str(exc))
                        return True
                    if not admission.admitted:
                        self._record("admission_blocked", unit, "pending" if reserved else "failed",
                                     attempt_id=data["attempt_id"], available_kib=admission.available_kib,
                                     required_kib=admission.required_kib,
                                     reason="insufficient host memory")
                        return True
                    self.processes.launch(attempt, lock_fd)
                except (OSError, RuntimeError, ValueError) as exc:
                    # An adapter can fail after the side effect. Its durable
                    # registration, when present, is authoritative.
                    if self.processes.observe(directory).started is None:
                        self._fail(unit, history, data["attempt_id"], str(exc))
                        return True
            self._record("launched", unit, **data)
            return True
        if last.event == "launched":
            return self._collect(unit, history, data, observed)
        raise ValidationError(f"unexpected running stage: {last.event}")

    def _reserved(self, exclude=None):
        return sum(history[-1].data["reserved_kib"] for unit_id, history in self.events.items()
                   if unit_id != exclude and history and history[-1].event in {"launch_intent", "launched"}
                   and self.state.unit_statuses[unit_id] == "running")

    def _process_boundary(self, unit, last):
        data = last.data
        self.processes.stop(self.directory / data["attempt_id"])
        decision = self.approvals.decide(self._request(data))
        if decision.action == "allow":
            self._record("approval_allowed", unit, "pending", request_id=data["request_id"],
                         scope=data["scope"], actor=decision.actor, rule=decision.rule)
            return True
        if decision.reason in {"denied", "expired"}:
            self._record("approval_closed", unit, "blocked_contract_mismatch", reason=decision.reason,
                         request_id=data["request_id"], actor=decision.actor, rule=decision.rule)
            return True
        return False

    def _accept(self, all_events, ready):
        final = next((event for event in reversed(all_events) if event.event == "final_intent"), None)
        if final is None or final.data["commit"] != self._current():
            self._record("final_intent", commit=self._current())
            return True
        result = self._check(final.data["commit"], ready, behavioral=True)
        success = result.passed
        if self.manifest.mode == "merge_all":
            success = success and all(status == "passed" for status in self.state.unit_statuses.values())
        blocked = any(status == "blocked_contract_mismatch" for status in self.state.unit_statuses.values())
        attempted = any(event.event == "integration_fix_intent" for event in all_events)
        if (not success and not result.passed and self.manifest.mode == "merge_all"
                and all(status == "passed" for status in self.state.unit_statuses.values())
                and not attempted):
            self._record("final_acceptance_failed", passed=False, evidence=result.evidence,
                         commit=final.data["commit"])
            return True
        self._record("final_acceptance", run_status="passed" if success else (
            "blocked" if blocked else "failed"), passed=success, evidence=result.evidence,
            commit=final.data["commit"])
        return True

    def _integration_fix(self, events, lock_fd):
        failure = next((e for e in reversed(events) if e.event == "final_acceptance_failed"), None)
        if failure is None:
            return None
        intent = next((e for e in events if e.event == "integration_fix_intent"), None)
        if intent is None:
            paths = self.git.changes(self.integration, self.base, failure.data["commit"])
            if not paths:
                self._record("final_acceptance", run_status="failed", passed=False,
                             evidence=failure.data["evidence"], commit=failure.data["commit"])
                return "progress"
            unit = self._profile(TaskUnit("integration-fix", "Fix the failed integration acceptance.",
                                          tuple(paths)))
            eta = eta_prior_seconds(unit)
            if eta is None:
                eta = max(self.etas.values())
            self._record("integration_fix_intent", attempt_id=stable_id("attempt", (self.run_id, "integration-fix")),
                         base=failure.data["commit"], paths=json.dumps(paths),
                         guidance="Fix final acceptance failure:\n" + (failure.data["evidence"] or ""),
                         deadline_seconds=self.policy.deadline_seconds(eta))
            return "progress"
        data = intent.data
        finished = next((e for e in events if e.event == "integration_fix_finished"), None)
        if finished is not None:
            if not finished.data.get("commit"):
                self._record("final_acceptance", run_status="failed", passed=False,
                             evidence=failure.data["evidence"], commit=failure.data["commit"],
                             repair_reason=finished.data.get("reason"))
                return "progress"
            return None
        unit = self._profile(TaskUnit("integration-fix", "Fix the failed integration acceptance.",
                                      tuple(json.loads(data["paths"]))))
        directory = self.directory / data["attempt_id"]
        observed = self.processes.observe(directory)
        if observed.started is None:
            try:
                admission = check_admission(unit.resource_class, meminfo=self.meminfo,
                                            heavy_kib=self.limits.heavy_kib)
                if not admission.admitted:
                    raise ValidationError("insufficient host memory")
                self.processes.launch(self._attempt(unit, data), lock_fd)
            except (OSError, RuntimeError, ValueError) as exc:
                if self.processes.observe(directory).started is None:
                    self._record("integration_fix_finished", reason=str(exc))
                    return "progress"
            return "progress"
        boundary = next((e for _, e in observed.events if e.get("event") in
                         {"boundary", "blocked_contract_mismatch"}), None)
        timeout = observed.evidence if observed.exit_code == 124 else self._worker_limits(observed, data["deadline_seconds"])
        if boundary or timeout:
            self.processes.stop(directory)
            self._record("integration_fix_finished", reason=str(boundary or timeout))
            return "progress"
        if observed.alive:
            return "waiting"
        if observed.exit_code != 0:
            self._record("integration_fix_finished", reason=observed.evidence or "integration fix worker failed")
            return "progress"
        try:
            candidate = self.git.snapshot(directory / "checkout", data["base"], unit.write_files)
            if candidate == data["base"]:
                raise ValidationError("integration fix produced no changes")
            self.git.import_commit(self.integration, directory / "checkout", candidate)
            self._record("integration_fix_merge_intent", before=data["base"], after=candidate)
        except (GitError, OSError, ValueError) as exc:
            self._record("integration_fix_finished", reason=str(exc))
        return "progress"

    def _integrate_next(self, all_events):
        if self.manifest.mode == "pick_best":
            if any(status not in _TERMINAL for status in self.state.unit_statuses.values()):
                return False
            winner = next((event for event in all_events if event.event == "winner_integrated"), None)
            if winner:
                selected = tuple(unit for unit in self.order if unit.unit_id == winner.data["winner"])
                return self._accept(all_events, selected)
            viable = [event for event in all_events if event.event == "candidate_ready"]
            if not viable:
                self._record("no_candidate_passed", run_status="failed",
                             evidence="no candidate met the common acceptance criteria")
                return True
            selected = min(viable, key=lambda event: (-event.data["score"], event.unit_id))
            self._record("merge_intent", before=self.base, after=selected.data["candidate"],
                         winner=selected.unit_id)
            return True

        merged = tuple(
            unit if self.state.unit_statuses[unit.unit_id] == "passed" else self._partial_unit(
                unit, tuple(json.loads(self.events[unit.unit_id][-1].data["partial_paths"])))
            for unit in self.order
            if self.state.unit_statuses[unit.unit_id] == "passed" or (
                self.events[unit.unit_id] and self.events[unit.unit_id][-1].event == "partial_integrated")
        )
        for unit in self._integration_order:
            status = self.state.unit_statuses[unit.unit_id]
            if status in _TERMINAL or status == "escalated":
                continue
            if any(self.state.unit_statuses[key] == "escalated" for key in self._ancestors[unit.unit_id]):
                continue
            history = self.events[unit.unit_id]
            if history and history[-1].event in {"candidate_ready", "partial_ready"}:
                self._merge_intent(unit, history[-1].data, merged)
                return True
            # Independent units may run ahead, but their merge order is fixed.
            return False
        if all(status in _TERMINAL for status in self.state.unit_statuses.values()):
            return self._accept(all_events, merged)
        return False

    def _load_conflicts(self):
        if hasattr(self, "_conflicts"):
            return self._conflicts
        self._ancestors = {}
        self._invalid_writes = {}
        valid = []
        for unit in self.order:
            direct = set(unit.depends_on)
            self._ancestors[unit.unit_id] = direct.union(*(self._ancestors[key] for key in direct))
            try:
                detect_write_conflicts((unit,), repo=self.integration)
            except (ValueError, RuntimeError, OSError) as exc:
                self._invalid_writes[unit.unit_id] = str(exc)
            else:
                valid.append(unit)
        result = {}
        if self.manifest.mode == "merge_all":
            # HEAD remains the pinned base in this private checkout.
            result = {unit.unit_id: set() for unit in valid}
            for conflict in detect_write_conflicts(tuple(valid), repo=self.integration):
                result[conflict.second_unit].add(conflict.first_unit)
        self._conflicts = result
        self._integration_order = self.order
        if self.manifest.mode == "merge_all" and (self.policy.integration_wave or
                any(unit.integration_wave is not None for unit in self.order)):
            depths = {}
            for unit in self.order:
                depths[unit.unit_id] = max((depths[key] + 1 for key in unit.depends_on), default=0)
            positions = {unit.unit_id: index for index, unit in enumerate(self.order)}
            remaining = {unit.unit_id: unit for unit in self.order}
            ordered = []
            while remaining:
                eligible = [unit for unit in remaining.values()
                            if not ((set(unit.depends_on) | result.get(unit.unit_id, set()))
                                    & remaining.keys())]
                def priority(unit):
                    wave = unit.integration_wave
                    if wave is None and self.policy.integration_wave:
                        wave = depths[unit.unit_id]
                    return (wave is None, wave if wave is not None else 0,
                            positions[unit.unit_id])
                unit = min(eligible, key=priority)
                ordered.append(unit)
                del remaining[unit.unit_id]
            self._integration_order = tuple(ordered)
        return result

    def _step(self, lock_fd, all_events):
        if self.state.status in {"passed", "failed", "blocked"}:
            return "done"
        if all_events and all_events[-1].event == "integration_fix_merge_intent":
            data = all_events[-1].data
            current = self._current()
            if current == data["before"]:
                self.git.update(self.integration, current, data["after"])
            elif current != data["after"]:
                raise ValidationError("integration ref diverged from repair intent")
            self._record("integration_fix_finished", commit=data["after"])
            return "progress"
        repair = self._integration_fix(all_events, lock_fd)
        if repair is not None:
            return repair
        if all_events and all_events[-1].event == "merge_intent":
            self._settle_merge(all_events[-1])
            return "progress"
        self.events = {unit.unit_id: [] for unit in self.order}
        for event in all_events:
            if event.unit_id is not None:
                self.events[event.unit_id].append(event)
        conflicts = self._load_conflicts()

        for unit in self.order:
            key = unit.unit_id
            history = self.events[key]
            status = self.state.unit_statuses[key]
            if status == "escalated" and self._process_boundary(unit, history[-1]):
                return "progress"
            if status == "running" and self._advance_attempt(unit, history, lock_fd):
                return "progress"
            if status == "pending" and any(self.state.unit_statuses[dep] in _FAILED
                                          for dep in unit.depends_on):
                self._record("dependency_skipped", unit, "skipped", reason="prerequisite failed")
                return "progress"

        if self._integrate_next(all_events):
            return "progress"

        slots = sum(history and history[-1].event in {"launch_intent", "launched"}
                    for history in self.events.values() if history)
        if slots < self.policy.worker_count:
            for unit in self.order:
                key = unit.unit_id
                if self.state.unit_statuses[key] != "pending":
                    continue
                if any(self.state.unit_statuses[dep] != "passed" for dep in unit.depends_on):
                    continue
                if key in self._invalid_writes:
                    self._record("invalid_write", unit, "blocked_contract_mismatch",
                                 reason=self._invalid_writes[key])
                    return "progress"
                if any(self.state.unit_statuses[other] not in (_TERMINAL | {"escalated"})
                       and not any(self.state.unit_statuses[dep] == "escalated"
                                   for dep in self._ancestors[other])
                       for other in conflicts.get(key, ())):
                    continue
                seed = worker_seed(unit.model, unit.effort)
                if seed and seed.max_concurrent:
                    active = sum(history[-1].data["model"] == unit.model
                                 for history in self.events.values() if history
                                 and history[-1].event in {"launch_intent", "launched"})
                    if active >= seed.max_concurrent:
                        continue
                if self.etas[key] is None:
                    self._record("missing_eta", unit, "failed", reason="bounded planner ETA required")
                    return "progress"
                try:
                    admission = self._admission(unit, self._reserved())
                except (OSError, ValidationError) as exc:
                    self._record("admission_blocked", unit, "failed", reason=str(exc))
                    return "progress"
                if not admission.admitted:
                    if slots:
                        continue
                    self._record("admission_blocked", unit, "failed", reason="insufficient host memory",
                                 available_kib=admission.available_kib, required_kib=admission.required_kib)
                    return "progress"
                history = self.events[key]
                last = next((event for event in reversed(history)
                             if event.event not in {"launch_intent", "admission_blocked"}), None)
                if last and last.event == "worker_failure":
                    self._launch_intent(unit, history, reason=last.data["retry"],
                                        guidance=f"Resolve prior local failure: {last.data['reason']}")
                elif last and last.event == "approval_allowed":
                    self._launch_intent(unit, history, reason="approved", guidance=(
                        f"User authorization from {last.data['actor']} applies only to "
                        f"{last.data['scope']}. Approval receipt {last.data['request_id']}."))
                else:
                    self._launch_intent(unit, history)
                return "progress"
        if slots:
            return "waiting"
        if "escalated" in self.state.unit_statuses.values():
            if self.state.status != "escalated":
                self._record("approval_wait", run_status="escalated",
                             evidence="one or more units are held for explicit approval")
            return "done"
        raise ValidationError("scheduler cannot advance or identify a pending side effect")

    def run(self) -> RunResult:
        """Advance until final acceptance or until only user-held work remains."""
        setup = False
        while True:
            with self._lock() as lock_fd:
                if not setup:
                    self._setup()
                    setup = True
                else:
                    self.state = self.store.resume()
                events = tuple(self.store.events())
                outcome = self._step(lock_fd, events)
                if outcome == "done":
                    winner = next((event.data["winner"] for event in events
                                   if event.event == "winner_integrated"), None)
                    expected = next((event.data["commit"] for event in reversed(events)
                                     if event.event in {"integrated", "partial_integrated",
                                                        "winner_integrated", "integration_fix_finished"} and event.data.get("commit")), self.base)
                    destination = self._current()
                    if destination != expected:
                        raise ValidationError("integration ref disagrees with the run journal")
                    return RunResult(self.state, destination, self.integration, winner)
            if outcome == "waiting":
                self.sleep(self.limits.poll_seconds)
