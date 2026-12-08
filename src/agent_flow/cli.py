"""Command-line entry points for repository and host checks."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .harness import MEMORY_KIB, check_contracts, detect_write_conflicts, mem_available_kib
from .schema import PlanManifest
from .state import StateStore


def _manifest(path: Path) -> PlanManifest:
    return PlanManifest.from_json(path.read_text(encoding="utf-8"))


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
    commands.add_parser("check-host", help="report live memory admission")
    args = parser.parse_args(argv)

    try:
        match args.command:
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
            case "check-host":
                available = mem_available_kib()
                result = {"available_kib": available, "resources": {
                    name: {"required_kib": threshold, "admitted": available >= threshold}
                    for name, threshold in MEMORY_KIB.items()
                }}
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"agent-flow: {exc}", file=sys.stderr)
        return 2
