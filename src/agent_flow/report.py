"""Read-only summaries of durable run state, usage, and records."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .schema import ValidationError, load_json
from .state import StateStore


_USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def _read_usage(path):
    usage = load_json(path.read_text(encoding="utf-8"))
    if not isinstance(usage, dict):
        raise ValidationError(f"{path}: expected an object")
    totals = {}
    for field in _USAGE_FIELDS:
        value = usage.get(field, 0)
        if type(value) is not int or value < 0:
            raise ValidationError(f"{path}: {field} must be a nonnegative integer")
        totals[field] = value
    return totals


def summarize_run(run_dir, *, records_db=None):
    """Summarize the latest durable state and artifacts in a run directory."""
    directory = Path(run_dir)
    state = StateStore(directory / "state.json").inspect()
    totals = dict.fromkeys(_USAGE_FIELDS, 0)
    for attempt in directory.glob("attempt-*"):
        if not attempt.is_dir():
            continue
        usage_path = attempt / "usage.json"
        try:
            usage = _read_usage(usage_path)
        except FileNotFoundError:
            continue
        for field in _USAGE_FIELDS:
            totals[field] += usage[field]

    try:
        planner_totals = _read_usage(directory / "planner_usage.json")
    except FileNotFoundError:
        planner_totals = None

    database = Path(records_db).expanduser() if records_db is not None else directory / "records.sqlite"
    if records_db is None and not database.exists():
        counts = {}
    else:
        counts = summarize_records(database)["record_counts"]
    report = {"status": state.status, "unit_statuses": state.unit_statuses,
              "token_totals": totals, "record_counts": counts}
    if planner_totals is not None:
        report["planner_token_totals"] = planner_totals
    return report


def summarize_records(db_path):
    """Summarize all records and journal run IDs in insertion recency order."""
    database = Path(db_path).expanduser()
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            counts = dict(db.execute("SELECT kind, COUNT(*) FROM history GROUP BY kind"))
            run_ids = []
            seen = set()
            for (payload,) in db.execute(
                    "SELECT payload FROM history WHERE kind = 'journal' ORDER BY rowid DESC"):
                item = json.loads(payload)
                run_id = item["run_id"]
                if not isinstance(run_id, str):
                    raise ValueError("journal run_id must be a string")
                if run_id not in seen:
                    seen.add(run_id)
                    run_ids.append(run_id)
    except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        raise ValidationError(f"{database}: {exc}") from exc
    return {"record_counts": counts, "run_ids": run_ids}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(summarize_run(args.run_dir), sort_keys=True, separators=(",", ":")))
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"agent-flow: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
