"""Run independent agent-flow goals with bounded concurrency."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import time


@dataclass(frozen=True)
class BatchItem:
    run_id: str
    repo: Path
    run_dir: Path
    goal_file: Path
    acceptance: tuple[str, ...]
    verify_cmd: str
    model: str | None = None
    effort: str | None = None
    planner_model: str = "gpt-6.2-sol"
    planner_effort: str = "low"
    tradeoff: str = "balanced"


def load_batch(path: str | Path) -> tuple[BatchItem, ...]:
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("batch spec must be a JSON list")
    items = []
    ids = set()
    for entry in data:
        if not isinstance(entry, dict):
            raise ValueError("each batch item must be an object")
        def required_string(key):
            value = entry.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{key} must be a non-empty string")
            return value
        run_id = required_string("run_id")
        if run_id in ids:
            raise ValueError(f"duplicate run_id: {run_id}")
        ids.add(run_id)
        def item_path(key):
            value = Path(required_string(key))
            return value if value.is_absolute() else path.parent / value
        repo, run_dir, goal_file = (item_path(key) for key in ("repo", "run_dir", "goal_file"))
        if not repo.is_dir():
            raise ValueError(f"repo is not an existing directory: {repo}")
        if not goal_file.is_file():
            raise ValueError(f"goal_file is not an existing file: {goal_file}")
        acceptance = entry.get("acceptance")
        if not isinstance(acceptance, list) or not acceptance or any(
            not isinstance(value, str) or not value.strip() for value in acceptance
        ):
            raise ValueError("acceptance must be a non-empty list of non-empty strings")
        optional = {}
        for key in ("model", "effort", "planner_model", "planner_effort", "tradeoff"):
            if key in entry:
                value = entry[key]
                if value is None and key in ("model", "effort"):
                    optional[key] = None
                elif not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{key} must be a non-empty string")
                else:
                    optional[key] = value
        if optional.get("effort") not in (None, "low", "medium", "high", "xhigh"):
            raise ValueError("invalid effort")
        if optional.get("tradeoff", "balanced") not in ("fast", "balanced", "cheap"):
            raise ValueError("invalid tradeoff")
        items.append(BatchItem(run_id, repo, run_dir, goal_file, tuple(acceptance),
                               required_string("verify_cmd"), **optional))
    return tuple(items)


def run_batch(items: tuple[BatchItem, ...], *, max_parallel: int = 3,
              records_db: Path | None = None, auth_source: Path | None = None,
              codex_bin: Path | None = None, runner=None) -> dict:
    if not isinstance(max_parallel, int) or isinstance(max_parallel, bool) or max_parallel < 1:
        raise ValueError("max_parallel must be at least 1")

    def default_runner(item):
        command = [sys.executable, "-m", "agent_flow", "run", "--run-id", item.run_id,
                   "--repo", str(item.repo), "--run-dir", str(item.run_dir),
                   "--goal-file", str(item.goal_file), "--verify-cmd", item.verify_cmd,
                   "--planner-model", item.planner_model, "--planner-effort", item.planner_effort,
                   "--tradeoff", item.tradeoff]
        for criterion in item.acceptance:
            command.extend(("--acceptance", criterion))
        for flag, value in (("--model", item.model), ("--effort", item.effort),
                            ("--records-db", records_db), ("--auth-source", auth_source),
                            ("--codex-bin", codex_bin)):
            if value is not None:
                command.extend((flag, str(value)))
        start = time.perf_counter()
        process = subprocess.run(command, capture_output=True, text=True, env=os.environ.copy())
        elapsed = time.perf_counter() - start
        try:
            summary = json.loads(process.stdout)
            if not isinstance(summary, dict):
                summary = {}
        except ValueError:
            summary = {}
        return {"exit_code": process.returncode, "elapsed_seconds": elapsed,
                "status": summary.get("status", "passed" if process.returncode == 0 else "failed"),
                "commit": summary.get("commit"),
                "error": summary.get("error") or (process.stderr.strip() if process.returncode else None)}

    selected_runner = runner if runner is not None else default_runner
    def execute(item):
        start = time.perf_counter()
        try:
            result = selected_runner(item)
            exit_code = result.get("exit_code", 0 if result.get("status") == "passed" else 1)
            status = "passed" if exit_code == 0 and result.get("status", "passed") == "passed" else "failed"
            return {"run_id": item.run_id, "status": status, "exit_code": exit_code,
                    "elapsed_seconds": result.get("elapsed_seconds", time.perf_counter() - start),
                    "commit": result.get("commit"), "error": result.get("error")}
        except Exception as exc:
            return {"run_id": item.run_id, "status": "failed", "exit_code": 1,
                    "elapsed_seconds": time.perf_counter() - start, "commit": None, "error": str(exc)}

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max_parallel) as executor:
        results = list(executor.map(execute, items))
    passed = sum(result["status"] == "passed" for result in results)
    return {"total": len(results), "passed": passed, "failed": len(results) - passed,
            "elapsed_seconds": time.perf_counter() - start, "results": results}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec")
    parser.add_argument("--max-parallel", type=int, default=3)
    parser.add_argument("--records-db", type=Path)
    parser.add_argument("--auth-source", type=Path)
    parser.add_argument("--codex-bin", type=Path)
    try:
        args = parser.parse_args(argv)
        result = run_batch(load_batch(args.spec), max_parallel=args.max_parallel,
                           records_db=args.records_db, auth_source=args.auth_source,
                           codex_bin=args.codex_bin)
    except SystemExit as exc:
        return int(exc.code)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return int(result["failed"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
