"""Codex CLI adapters for the local supervisor and goal manager."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from ._worker import atomic_json
from .harness import build_codex_home, worker_environment
from .records import Decision
from .runner import Attempt, LocalGit, LocalProcesses
from .schema import Goal, PlanManifest, ValidationError, load_json


@dataclass(frozen=True)
class CodexConfig:
    codex_bin: str = "codex"
    auth_source: str | Path | None = None
    sandbox: str = "workspace-write"
    default_model: str = "gpt-6.1-terra"
    default_effort: str = "low"
    extra_args: tuple[str, ...] = ()
    launcher_path: str | None = None


def _seed_home(home: Path, config: CodexConfig) -> None:
    if config.auth_source is not None:
        source = Path(config.auth_source).expanduser()
        if source.is_dir():
            source /= "auth.json"
        with source.open("rb") as auth:
            fd = os.open(home / "auth.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as target:
                os.fchmod(target.fileno(), 0o600)
                shutil.copyfileobj(auth, target)
    with (home / "config.toml").open("x", encoding="utf-8") as stream:
        stream.write('cli_auth_credentials_store = "file"\napproval_policy = "never"\n')


def _argv(config, checkout, *, sandbox, model, effort, extra_args):
    executable = os.fspath(config.codex_bin)
    if os.path.dirname(executable):
        executable = str(Path(executable).expanduser().absolute())
    return [executable, "exec", "--json", "--sandbox", sandbox, "-m", model,
            "-c", f"model_reasoning_effort={json.dumps(effort)}",
            "-C", str(checkout), *extra_args, "-"]


class CodexProcesses(LocalProcesses):
    """Run Codex under the local process supervisor and persist its JSONL."""

    def __init__(self, config: CodexConfig = CodexConfig()):
        self.config = config
        super().__init__(self._command)

    def _command(self, attempt: Attempt):
        _seed_home(Path(attempt.environment["CODEX_HOME"]), self.config)
        unit = attempt.unit
        model = unit.model or self.config.default_model
        effort = (self.config.default_effort if unit.model is None and unit.effort == "low"
                  else unit.effort)
        argv = _argv(self.config, attempt.checkout, sandbox=self.config.sandbox,
                     model=model, effort=effort, extra_args=self.config.extra_args)
        bridge = Path(__file__).with_name("_codex_bridge.py").resolve()
        return [sys.executable, "-I", str(bridge), str(attempt.directory), *argv]

    def launch(self, attempt: Attempt, lock_fd: int) -> None:
        if self.config.launcher_path is not None and not attempt.path_overridden:
            attempt = replace(attempt, environment={**attempt.environment,
                                                    "PATH": self.config.launcher_path})
        super().launch(attempt, lock_fd)


def _planner_prompt(goal: Goal, decision: Decision, *, repo_files: tuple[tuple[str, int], ...] = ()) -> str:
    inputs = {"goal": goal.to_dict(), "policy": decision.policy.to_dict(),
              "cohorts": decision.cohorts, "inference_ids": decision.inference_ids}
    prompt = (
        "Plan the supplied goal for agent-flow. Preserve the goal object exactly. "
        "Return only a single JSON PlanManifest object, without Markdown.\n"
        "Inspect workspace files when present to understand the repository structure, "
        "build files, and existing code. Declare contracts only for Python files and "
        "omit contracts for non-Python files such as .java, .gradle, and .md.\n"
        'Use schema_version 1 and mode "merge_all" for complementary work or "pick_best" '
        "for at least two independent candidates. Include goal, units, and 3 to 5 distinct "
        "active_rules. Each unit needs unit_id, objective, write_files (a list of exact "
        "repository-relative file paths), and a positive eta_seconds estimate. "
        "Copy exact function signatures, field names, defaults, and numeric bounds verbatim from the goal into each unit's objective. "
        "Optional "
        "unit fields are depends_on (unit IDs), read_files (objects with path and optional "
        "inclusive start_line and end_line), contracts (objects with Python path and "
        "optional provides list of symbols), model, effort (low, medium, high, xhigh), "
        "resource_class (light or heavy), and tags as a JSON object mapping 3–5 string keys "
        "to string values, never a list. The current schema permits only 3–4 keys from "
        "complexity, coupling, test_weight, and domain, with compact string values. "
        "Run targeted tests for edited modules. Put an edited source file and its existing "
        "paired test in the same unit's write_files. Use the supplied policy to choose "
        "unit profiles and align the work with the acceptance criteria. "
        "Use repository files to identify existing code and tests before assigning work. "
        "Assign each file to at most one unit to avoid overlapping writes. "
        "Choose focused units with explicit dependencies when work must be ordered. "
        "Never require a unit in active_rules or its objective to invoke a file created by a parallel sibling unit. "
        "Any documentation or test unit that verifies a newly added CLI command or "
        "symbol must list the implementing unit's ID in depends_on."
    )
    if repo_files:
        prompt += "\nRepository files:\n" + "\n".join(
            f"{path} ({lines} lines)" for path, lines in repo_files)
    return prompt + "\n\n" + json.dumps(inputs, ensure_ascii=False)


def _planner_output(argv, checkout, environment, prompt):
    try:
        with subprocess.Popen(argv, cwd=checkout, env=environment, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=True, umask=0o077) as process:
            try:
                stdout, _ = process.communicate(prompt.encode("utf-8"), timeout=300)
            finally:
                # Close out any tools that outlived the planner process.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.returncode:
                raise ValidationError(f"Codex planner exited with code {process.returncode}")
    except subprocess.TimeoutExpired as exc:
        raise ValidationError("Codex planner timed out") from exc
    except OSError as exc:
        raise ValidationError(f"could not run Codex planner: {exc}") from exc
    return stdout


def codex_planner(config: CodexConfig, *, repo: str | Path | None = None,
                  model="gpt-6.2-sol", effort="low", usage_path: str | Path | None = None):
    """Return a read-only planner callable for manager.run_goal."""

    def plan(goal: Goal, decision: Decision) -> PlanManifest:
        with tempfile.TemporaryDirectory(prefix="agent-flow-planner-") as temp:
            checkout = Path(temp) / "workspace"
            if repo is None:
                checkout.mkdir()
            else:
                LocalGit().export_head(Path(repo).expanduser(), checkout)
                # Apply the worker exclusion policy to the exported tree before
                # inventory or the planner can observe it; the export has no Git metadata.
                for root, dirs, files in os.walk(checkout, topdown=True, followlinks=False):
                    for name in dirs[:]:
                        path = Path(root) / name
                        if LocalGit._excluded(path.relative_to(checkout)):
                            if path.is_symlink():
                                path.unlink()
                            else:
                                shutil.rmtree(path)
                            dirs.remove(name)
                    for name in files:
                        path = Path(root) / name
                        if LocalGit._excluded(path.relative_to(checkout)):
                            path.unlink()
            home = build_codex_home(temp)
            try:
                _seed_home(home, config)
            except OSError as exc:
                raise ValidationError(f"could not seed Codex planner home: {exc}") from exc
            environment = worker_environment(
                home, launcher_path=os.defpath if config.launcher_path is None else config.launcher_path)
            argv = _argv(config, checkout, sandbox="read-only", model=model, effort=effort,
                         extra_args=("--skip-git-repo-check",))
            if repo is None:
                prompt = _planner_prompt(goal, decision)
            else:
                paths = sorted((path for path in checkout.rglob("*")
                                if not path.is_symlink() and path.is_file()),
                               key=lambda path: path.relative_to(checkout).as_posix())[:200]
                repo_files = tuple((path.relative_to(checkout).as_posix(),
                                    len(path.read_bytes().splitlines())) for path in paths)
                prompt = _planner_prompt(goal, decision, repo_files=repo_files)
            totals = dict.fromkeys(("input_tokens", "cached_input_tokens", "output_tokens",
                                    "reasoning_output_tokens"), 0)
            for attempt in range(2):
                output = _planner_output(argv, checkout, environment, prompt)
                final = None
                try:
                    for line in output.splitlines():
                        event = json.loads(line)
                        if not isinstance(event, dict):
                            raise ValidationError("Codex planner event must be an object")
                        if event.get("type") == "turn.failed":
                            raise ValidationError("Codex planner turn failed")
                        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                            usage = event["usage"]
                            for field in totals:
                                value = usage.get(field, 0)
                                if type(value) is int and value >= 0:
                                    totals[field] += value
                        item = event.get("item")
                        if (event.get("type") == "item.completed" and isinstance(item, dict)
                                and item.get("type") == "agent_message"):
                            final = item.get("text")
                    if not isinstance(final, str):
                        raise ValidationError("Codex planner produced no final message")
                except (ValueError, RecursionError) as exc:
                    raise ValidationError(f"invalid Codex planner output: {exc}") from exc
                try:
                    normalized = final.strip()
                    fenced = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", normalized, re.DOTALL | re.IGNORECASE)
                    data = load_json(fenced.group(1) if fenced else normalized)
                    manifest = PlanManifest.from_dict(data)
                    if manifest.goal != goal:
                        raise ValidationError("Codex planner changed the intake goal")
                except (ValueError, RecursionError) as exc:
                    if attempt:
                        raise ValidationError(f"invalid Codex planner output: {exc}") from exc
                    prompt += f"\n\nThe previous manifest failed validation: {exc}\nReturn a corrected manifest."
                    continue
                if usage_path is not None:
                    atomic_json(Path(usage_path), totals)
                return manifest

    return plan
