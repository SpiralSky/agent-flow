"""Run agent-flow goals and inspect manifests, run state, and host checks."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from ._worker import atomic_json
from .approvals import Approvals
from .batch import load_batch, run_batch
from .backlog import load_backlog, run_backlog
from .codex import CodexConfig, CodexProcesses, codex_planner
from .harness import MEMORY_KIB, check_contracts, detect_write_conflicts, mem_available_kib
from .manager import run_goal
from .notify import export_pending_approvals
from .records import Records, stable_id
from .report import calibrate_eta, format_digest, run_status, summarize_history, summarize_portfolio, summarize_records, summarize_run, summarize_shadow
from .runner import Limits, Verification, _alternate_git_dir, _dirty_status, _git_layout_args
from .schema import Goal, PlanManifest, ValidationError, _identifier
from .state import StateStore


def _manifest(path: Path) -> PlanManifest:
    return PlanManifest.from_json(path.read_text(encoding="utf-8"))


def _tool_timeout(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("tool timeout must be a positive finite number") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("tool timeout must be a positive finite number")
    return seconds


def _run(args):
    extra_env = {}
    for item in args.env:
        key, separator, value = item.partition("=")
        if not separator or not key:
            raise ValidationError("--env must be KEY=VAL with a non-empty key")
        extra_env[key] = value
    args.extra_env = extra_env or None
    repo = args.repo.expanduser().resolve(strict=True)
    directory = args.run_dir.expanduser().resolve()
    objective = (args.goal_file.expanduser().read_text(encoding="utf-8").rstrip("\n")
                 if args.goal_file is not None else args.goal)
    criteria = tuple(args.acceptance)
    run_id = args.run_id if args.run_id is not None else stable_id(
        "run", [str(repo), str(directory), objective, criteria, args.tradeoff])
    _identifier(run_id)
    manifest = _manifest(args.manifest.expanduser()) if args.manifest is not None else None
    goal = Goal(run_id, objective, criteria, args.tradeoff)
    if manifest is not None:
        frozen = manifest.goal
        if (goal.objective, goal.acceptance_criteria, goal.tradeoff) != (
                frozen.objective, frozen.acceptance_criteria, frozen.tradeoff):
            raise ValidationError("goal, acceptance criteria, and tradeoff must match the manifest")
        goal = frozen

    return _execute(args, repo, directory, run_id, goal, manifest)


def _execute(args, repo, directory, run_id, goal, manifest):
    if not args.verify_cmd.strip():
        raise ValidationError("--verify-cmd must be nonempty")
    for option in ("model", "planner_model", "planner_effort"):
        value = getattr(args, option)
        if value is not None and not value.strip():
            raise ValidationError(f"--{option.replace('_', '-')} must be nonempty")
    executable = str(args.codex_bin.expanduser().absolute()) if args.codex_bin else "codex"
    binary = shutil.which(executable)
    if binary is None:
        raise ValidationError(f"Codex executable not found or not executable: {executable}")
    auth = args.auth_source.expanduser().resolve() if args.auth_source is not None else None
    if auth is not None:
        if auth.is_dir():
            auth /= "auth.json"
        if not auth.is_file() or not os.access(auth, os.R_OK):
            raise ValidationError(f"Codex auth source is not a readable file: {auth}")
    launcher_path = os.pathsep.join(os.path.abspath(entry) for entry in os.get_exec_path())
    config = CodexConfig(codex_bin=str(Path(binary).absolute()), auth_source=auth,
                         launcher_path=launcher_path)
    planner = manifest if manifest is not None else codex_planner(
        config, repo=repo, model=args.planner_model, effort=args.planner_effort,
        usage_path=directory / "planner_usage.json")
    records_path = args.records_db.expanduser().resolve() if args.records_db is not None else None
    settings = {"repo": str(repo), "run_id": run_id, "verify_cmd": args.verify_cmd,
                "tool_timeout": args.tool_timeout, "codex_bin": str(Path(binary).absolute()),
                "auth_source": str(auth) if auth is not None else None,
                "records_db": str(records_path) if records_path is not None else None,
                "model": args.model, "effort": args.effort,
                "planner_model": args.planner_model, "planner_effort": args.planner_effort,
                "extra_env": args.extra_env}

    def publish(frozen):
        path = directory / "manifest.json"
        if path.exists():
            if _manifest(path) != frozen:
                raise ValidationError("saved manifest disagrees with run intake")
        else:
            atomic_json(path, frozen.to_dict())
        atomic_json(directory / "run_config.json", settings)

    def verify(checkout, _):
        try:
            result = subprocess.run(args.verify_cmd, cwd=checkout, shell=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace",
                                env={**os.environ, **(args.extra_env or {})},
                                timeout=args.tool_timeout)
        except subprocess.TimeoutExpired as exc:
            return Verification(False, f"Verification timed out after {exc.timeout} seconds")
        return Verification(result.returncode == 0, result.stdout)

    managed = run_goal(repo, directory, run_id, goal, planner=planner,
                       processes=CodexProcesses(config), verify=verify, on_manifest=publish,
                       extra_env=args.extra_env,
                       worker_model=args.model, worker_effort=args.effort,
                       limits=Limits(tool_seconds=args.tool_timeout),
                       records=Records(records_path) if records_path is not None else None)
    run = managed.run
    summary = {"status": run.state.status, "commit": run.commit,
               "integration_repo": str(run.integration_repo),
               "unit_statuses": run.state.unit_statuses, "decision_id": managed.decision_id,
               "record_count": len(managed.record_ids)}
    print(json.dumps(summary, sort_keys=True, separators=(",", ":")))
    return int(run.state.status != "passed")


def _resume(args):
    directory = args.run_dir.expanduser().resolve()
    manifest = _manifest(directory / "manifest.json")
    settings = json.loads((directory / "run_config.json").read_text(encoding="utf-8"))
    for name in ("verify_cmd", "tool_timeout", "codex_bin", "auth_source", "records_db",
                 "model", "effort", "planner_model", "planner_effort"):
        value = getattr(args, name)
        if value is None:
            value = settings[name]
        if name in ("codex_bin", "auth_source", "records_db") and value is not None:
            value = Path(value)
        setattr(args, name, value)
    args.extra_env = settings.get("extra_env") or None
    repo = Path(settings["repo"]).expanduser().resolve(strict=True)
    return _execute(args, repo, directory, settings["run_id"], manifest.goal, manifest)


def _diff(args):
    directory = args.run_dir.expanduser()
    if not directory.is_dir():
        raise ValueError(f"run directory does not exist: {directory}")
    repo = directory / "integration"
    if not repo.is_dir():
        raise ValueError(f"integration repository does not exist: {repo}")
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}

    def git(*arguments):
        result = subprocess.run(
            ["git", "-C", str(repo), *_git_layout_args(repo), *arguments], capture_output=True,
            text=True, encoding="utf-8", errors="replace", env=env)
        if result.returncode:
            raise ValueError(f"integration repository git {' '.join(arguments)}: "
                             f"{result.stderr.strip() or 'git command failed'}")
        return result.stdout

    root = git("rev-parse", "--show-toplevel").strip()
    if Path(root).resolve() != repo.resolve():
        raise ValueError(f"integration repository is not a Git checkout root: {repo}")
    git("rev-parse", "--verify", "refs/heads/agent-flow-accepted^{commit}")
    base = None
    journal = directory / "state.json.events.jsonl"
    if journal.is_file():
        with journal.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.endswith("\n"):
                    break
                event = json.loads(line)
                data = event.get("data", {})
                key = {"launch_intent": "base", "merge_intent": "before"}.get(event.get("event"))
                if key and isinstance(data, dict) and isinstance(data.get(key), str) and data[key]:
                    base = data[key]
                    break
    if base is None:
        plan = directory / "plan.json"
        if plan.is_file():
            base = json.loads(plan.read_text(encoding="utf-8")).get("base")
    if not isinstance(base, str) or not base:
        raise ValueError(f"pinned base not found in run directory: {directory}")
    # Resolve the revision before using it in a range, so it cannot be an option.
    base = git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    options = [] if args.patch else ["--stat"]
    print(git("-c", "core.fsmonitor=false", "diff", "--no-ext-diff", *options,
              f"{base}..agent-flow-accepted"), end="")
    return 0


def _apply(args):
    directory = args.run_dir.expanduser().resolve()
    if StateStore(directory / "state.json").inspect().status != "passed":
        raise ValueError("run status must be passed")
    integration = directory / "integration"
    repo = args.repo
    if repo is None:
        settings = json.loads((directory / "run_config.json").read_text(encoding="utf-8"))
        repo = Path(settings["repo"])
    repo = repo.expanduser().resolve(strict=True)
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}

    def git(path, *arguments, check=True):
        result = subprocess.run(["git", "-C", str(path), *_git_layout_args(path), *arguments], env=env,
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        if check and result.returncode:
            raise ValueError(f"git {' '.join(arguments)} in {path}: "
                             f"{result.stderr.strip() or 'git command failed'}")
        return result

    if not integration.is_dir():
        raise ValueError(f"integration checkout does not exist: {integration}")
    root = git(integration, "rev-parse", "--show-toplevel").stdout.strip()
    if Path(root).resolve() != integration.resolve():
        raise ValueError(f"integration is not a Git checkout root: {integration}")
    accepted = git(integration, "rev-parse", "--verify",
                   "refs/heads/agent-flow-accepted^{commit}").stdout.strip()
    if not repo.is_dir() or git(repo, "rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
        raise ValueError(f"target is not a Git working tree: {repo}")
    status = git(repo, "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "-z",
                 "--untracked-files=all").stdout
    if _dirty_status(status.encode("utf-8"), repo):
        raise ValueError(f"target working tree is dirty: {repo}")
    before = git(repo, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
    if before != accepted and git(integration, "merge-base", "--is-ancestor", before, accepted,
                                  check=False).returncode != 0:
        raise ValueError("target HEAD is not an ancestor of the accepted commit")
    already = before == accepted
    if not args.dry_run and not already:
        git(repo, "fetch", "--no-tags", str(_alternate_git_dir(integration) or integration),
            "refs/heads/agent-flow-accepted")
        fetched = git(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.strip()
        if fetched != accepted:
            raise ValueError("fetched commit differs from validated accepted commit")
        git(repo, "merge", "--ff-only", "FETCH_HEAD")
    result = {"applied": not args.dry_run, "dry_run": args.dry_run,
              "already_applied": already, "repo": str(repo), "before": before,
              "after": accepted}
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-flow", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate-manifest", help="validate a JSON plan")
    validate.add_argument("path", type=Path)
    contracts = commands.add_parser("check-contracts", help="check Python syntax and declared symbols")
    contracts.add_argument("repo", type=Path)
    contracts.add_argument("manifest", type=Path)
    state = commands.add_parser("inspect-state", help="print the latest durable run state")
    state.add_argument("state_path", type=Path)
    report = commands.add_parser("report", help="summarize a run")
    report.add_argument("run_dir", type=Path)
    report.add_argument("--records-db", type=Path)
    digest = commands.add_parser("digest", help="print a plain-text run or backlog digest")
    digest.add_argument("run_dir", type=Path)
    digest.add_argument("--records-db", type=Path)
    portfolio = commands.add_parser("portfolio", help="summarize an experiments directory")
    portfolio.add_argument("experiments_dir", type=Path)
    portfolio.add_argument("--records-db", type=Path)
    portfolio.add_argument("--json", action="store_true")
    diff = commands.add_parser("diff", help="show accepted changes")
    diff.add_argument("run_dir", type=Path)
    diff.add_argument("--patch", action="store_true")
    apply = commands.add_parser("apply", help="apply accepted changes")
    apply.add_argument("run_dir", type=Path)
    apply.add_argument("--repo", type=Path)
    apply.add_argument("--dry-run", action="store_true")
    status = commands.add_parser("status", help="show a run's current status")
    status.add_argument("run_dir", type=Path)
    status.add_argument("--records-db", type=Path)
    records = commands.add_parser("records", help="summarize a records database")
    records.add_argument("db_path", type=Path)
    shadow = commands.add_parser("shadow-status", help="summarize shadow evaluations")
    shadow.add_argument("db_path", type=Path)
    history = commands.add_parser("history", help="summarize run history")
    history.add_argument("db_path", type=Path)
    calibrate = commands.add_parser("calibrate", help="calibrate ETA estimates")
    calibrate.add_argument("db_path", type=Path)
    approvals = commands.add_parser("approvals", help="list pending approval requests")
    approvals.add_argument("run_dir", type=Path)
    notify = commands.add_parser("notify", help="export pending approvals to a queue")
    notify.add_argument("run_dir", type=Path)
    notify.add_argument("--queue-file", type=Path, required=True)
    notify.add_argument("--notify-cmd")
    approve = commands.add_parser("approve", help="respond to an approval request")
    approve.add_argument("run_dir", type=Path)
    approve.add_argument("request_id")
    decision = approve.add_mutually_exclusive_group(required=True)
    decision.add_argument("--allow", action="store_true")
    decision.add_argument("--deny", action="store_true")
    approve.add_argument("--actor", required=True)
    commands.add_parser("check-host", help="report live memory admission")
    batch = commands.add_parser("batch", help="run a batch of goals")
    batch.add_argument("spec", type=Path)
    batch.add_argument("--max-parallel", type=int, default=2)
    batch.add_argument("--records-db", type=Path)
    batch.add_argument("--auth-source", type=Path)
    batch.add_argument("--codex-bin")
    backlog = commands.add_parser("backlog", help="run a backlog of goals")
    backlog.add_argument("spec", type=Path)
    backlog.add_argument("--repo", type=Path)
    backlog.add_argument("--work-dir", type=Path)
    backlog.add_argument("--auto-apply", action="store_true")
    backlog.add_argument("--resume", action="store_true")
    backlog.add_argument("--continue-on-failure", action="store_true")
    backlog.add_argument("--records-db", type=Path)
    backlog.add_argument("--auth-source", type=Path)
    backlog.add_argument("--codex-bin")
    backlog.add_argument("--notify-queue", type=Path)
    backlog.add_argument("--notify-cmd")
    run = commands.add_parser("run", help="plan, execute, and verify a goal with Codex")
    run.add_argument("--env", action="append", default=[], metavar="KEY=VAL")
    run.add_argument("--repo", required=True, type=Path)
    run.add_argument("--run-dir", required=True, type=Path)
    run.add_argument("--run-id")
    run.add_argument("--records-db", type=Path)
    goal = run.add_mutually_exclusive_group(required=True)
    goal.add_argument("--goal")
    goal.add_argument("--goal-file", type=Path)
    run.add_argument("--acceptance", required=True, action="append")
    run.add_argument("--verify-cmd", required=True, help="shell command for acceptance verification")
    run.add_argument("--tool-timeout", type=_tool_timeout, default=Limits().tool_seconds,
                     metavar="SECONDS", help="maximum seconds for a tool call")
    run.add_argument("--tradeoff", choices=("fast", "balanced", "cheap"), default="balanced")
    run.add_argument("--codex-bin", type=Path)
    run.add_argument("--auth-source", type=Path)
    run.add_argument("--model")
    run.add_argument("--effort", choices=("low", "medium", "high", "xhigh"))
    run.add_argument("--planner-model", default="gpt-6.2-sol")
    run.add_argument("--planner-effort", default="low")
    run.add_argument("--manifest", type=Path, help="frozen plan to use without invoking a planner")
    resume = commands.add_parser("resume", help="resume a saved run")
    resume.add_argument("run_dir", type=Path)
    resume.add_argument("--records-db", type=Path)
    resume.add_argument("--verify-cmd")
    resume.add_argument("--tool-timeout", type=_tool_timeout, metavar="SECONDS")
    resume.add_argument("--codex-bin", type=Path)
    resume.add_argument("--auth-source", type=Path)
    resume.add_argument("--model")
    resume.add_argument("--effort", choices=("low", "medium", "high", "xhigh"))
    resume.add_argument("--planner-model")
    resume.add_argument("--planner-effort")
    args = parser.parse_args(argv)

    try:
        match args.command:
            case "batch":
                result = run_batch(load_batch(args.spec), max_parallel=args.max_parallel,
                                   records_db=args.records_db, auth_source=args.auth_source,
                                   codex_bin=args.codex_bin)
                print(json.dumps(result, sort_keys=True, separators=(",", ":")))
                return int(result["failed"] > 0)
            case "backlog":
                result = run_backlog(args.repo if args.repo is not None else Path.cwd(),
                                     args.work_dir if args.work_dir is not None else args.spec.with_name(args.spec.name + ".runs"),
                                     load_backlog(args.spec), auto_apply=args.auto_apply, resume=args.resume,
                                     stop_on_failure=not args.continue_on_failure,
                                     records_db=args.records_db, auth_source=args.auth_source,
                                     codex_bin=args.codex_bin, notify_queue=args.notify_queue,
                                     notify_cmd=args.notify_cmd)
                print(json.dumps(result, sort_keys=True, separators=(",", ":")))
                return int(result["status"] != "passed")
            case "run":
                return _run(args)
            case "resume":
                return _resume(args)
            case "validate-manifest":
                plan = _manifest(args.path)
                result = {"valid": True, "goal_id": plan.goal.goal_id, "units": len(plan.units),
                          "write_conflicts": [asdict(item) for item in detect_write_conflicts(plan.units)]}
            case "check-contracts":
                if not args.repo.is_dir():
                    raise ValueError(f"repository directory does not exist: {args.repo}")
                plan = _manifest(args.manifest)
                failures = [
                    {"unit_id": unit.unit_id, **asdict(failure)}
                    for unit in plan.units for failure in check_contracts(args.repo, unit.contracts)
                ]
                print(json.dumps({"passed": not failures, "failures": failures}, sort_keys=True))
                return int(bool(failures))
            case "inspect-state":
                result = StateStore(args.state_path).inspect().to_dict()
            case "report":
                print(json.dumps(summarize_run(args.run_dir, records_db=args.records_db), sort_keys=True, separators=(",", ":")))
                return 0
            case "digest":
                print(format_digest(args.run_dir, records_db=args.records_db))
                return 0
            case "portfolio":
                summary = summarize_portfolio(args.experiments_dir, records_db=args.records_db)
                if args.json:
                    print(json.dumps(summary, sort_keys=True, separators=(",", ":")))
                else:
                    print(f"Runs: {summary['total']} total, {summary['passed']} passed, "
                          f"{summary['running']} running, {summary['failed']} failed")
                    print(f"Pending approvals: {summary['pending_approvals']}")
                    for item in summary["recent_items"]:
                        print(f"Recent: {item['directory']} ({item['kind']}): {item['status']}")
                return 0
            case "apply":
                return _apply(args)
            case "diff":
                return _diff(args)
            case "status":
                snapshot = args.run_dir / "backlog_state.json"
                if not (args.run_dir / "state.json").exists() and snapshot.exists():
                    result = json.loads(snapshot.read_text(encoding="utf-8"))
                else:
                    result = run_status(args.run_dir, records_db=args.records_db)
                print(json.dumps(result, sort_keys=True, separators=(",", ":")))
                return 0
            case "records":
                print(json.dumps(summarize_records(args.db_path), sort_keys=True, separators=(",", ":")))
                return 0
            case "shadow-status":
                print(json.dumps(summarize_shadow(args.db_path), sort_keys=True, separators=(",", ":")))
                return 0
            case "history":
                print(json.dumps(summarize_history(args.db_path), sort_keys=True, separators=(",", ":")))
                return 0
            case "calibrate":
                print(json.dumps(calibrate_eta(args.db_path), sort_keys=True, separators=(",", ":")))
                return 0
            case "approvals":
                if not args.run_dir.is_dir():
                    raise ValueError(f"run directory does not exist: {args.run_dir}")
                database = args.run_dir / "approvals.sqlite"
                pending = Approvals(database).summarize_pending() if database.exists() else []
                result = {"pending_count": len(pending), "pending": pending}
            case "notify":
                if not args.run_dir.is_dir():
                    raise ValueError(f"run directory does not exist: {args.run_dir}")
                result = export_pending_approvals(args.run_dir, args.queue_file, notify_cmd=args.notify_cmd)
            case "approve":
                result = Approvals(args.run_dir / "approvals.sqlite").respond(
                    args.request_id, allow=args.allow, actor=args.actor)
            case "check-host":
                available = mem_available_kib()
                result = {"available_kib": available, "resources": {
                    name: {"required_kib": threshold, "admitted": available >= threshold}
                    for name, threshold in MEMORY_KIB.items()
                }}
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as exc:
        print(f"agent-flow: {exc}", file=sys.stderr)
        return 2
