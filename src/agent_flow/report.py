"""Read-only summaries of durable run state, usage, and records."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
from contextlib import closing
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from .approvals import Approvals
from .records import stable_id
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


def _usage_totals(directory):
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

    return totals, planner_totals


def _timing_details(events):
    """Collect initial launch metadata and one observed duration per attempt."""
    launches = {}
    attempts = {}
    for item in sorted(events, key=lambda event: event["sequence"]):
        data = item.get("data", {})
        unit = item.get("unit_id")
        if item["event"] == "launch_intent" and unit is not None:
            launches.setdefault(unit, data)
        elapsed = data.get("elapsed_seconds")
        attempt = data.get("attempt_id")
        if (unit is not None and isinstance(attempt, str)
                and type(elapsed) in (int, float)):
            attempts.setdefault((unit, attempt), elapsed)
    estimates = [data.get("eta_seconds") for data in launches.values()
                 if type(data.get("eta_seconds")) in (int, float)]
    units = {}
    for unit in dict.fromkeys([*launches, *(unit for unit, _ in attempts)]):
        data = launches.get(unit, {})
        units[unit] = {
            "raw_eta_seconds": data.get("raw_eta_seconds", data.get("eta_seconds")),
            "eta_seconds": data.get("eta_seconds"),
            "eta_multiplier": data.get("eta_multiplier", 1.0),
            "elapsed_seconds": round(sum((elapsed for (name, _), elapsed in attempts.items()
                                           if name == unit), 0.0), 2),
            "repo_key": data.get("repo_key"),
        }
    return {"estimated_seconds": round(sum(estimates, 0.0), 2),
            "elapsed_seconds": round(sum(attempts.values(), 0.0), 2)}, bool(estimates or attempts), units


def _timing(events):
    """Aggregate initial estimates and one observed duration per attempt."""
    timing, has_timing, _ = _timing_details(events)
    return timing, has_timing


def summarize_run(run_dir, *, records_db=None):
    """Summarize the latest durable state and artifacts in a run directory."""
    directory = Path(run_dir)
    store = StateStore(directory / "state.json")
    state = store.inspect()
    totals, planner_totals = _usage_totals(directory)
    database = Path(records_db).expanduser() if records_db is not None else directory / "records.sqlite"
    if records_db is None and not database.exists():
        counts = {}
    else:
        counts = summarize_records(database)["record_counts"]
    report = {"status": state.status, "unit_statuses": state.unit_statuses,
              "token_totals": totals, "record_counts": counts}
    timing, has_timing, unit_timings = _timing_details(event.to_dict() for event in store.events())
    if has_timing:
        report["timing"] = timing
        report["unit_timings"] = unit_timings
    if planner_totals is not None:
        report["planner_token_totals"] = planner_totals
    return report


def run_status(run_dir, records_db=None):
    """Return a read-only overview of a run and its outstanding approvals."""
    directory = Path(run_dir)
    try:
        state = StateStore(directory / "state.json").inspect()
    except FileNotFoundError:
        status, counts = "planning", {}
    else:
        status = state.status
        counts = dict(Counter(state.unit_statuses.values()))
    worker, planner = _usage_totals(directory)
    totals = {field: worker[field] + (planner[field] if planner is not None else 0)
              for field in _USAGE_FIELDS}
    return {"status": status, "unit_counts": counts, "token_totals": totals,
            "pending_approvals": _pending_approvals(directory / "approvals.sqlite")}


def _pending_approvals(database):
    if not database.exists():
        return 0
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = tuple(db.execute("SELECT kind, id, payload FROM history"))
        records = {key: json.loads(payload) for _, key, payload in rows}
        preferences = [(datetime.fromisoformat(records[key]["at"]), key, records[key])
                       for kind, key, _ in rows if kind == "preference"]
        now = datetime.now(UTC)
        pending = 0
        for kind, key, _ in rows:
            if kind != "request":
                continue
            request = records[key]
            request_id = request["request_id"]
            if (stable_id("response", request_id) in records
                    or Approvals._expired(request, now)
                    or stable_id("audit", request_id) in records):
                continue
            matching = [item for item in preferences if item[2]["scope"] == request["scope"]]
            if matching:
                selected = max(matching)[2]
                if selected["action"] != "allow" or not request["explicit"]:
                    continue
            pending += 1
        return pending
    except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        raise ValidationError(f"{database}: {exc}") from exc



def summarize_portfolio(experiments_dir, *, records_db=None):
    """Summarize immediate run and backlog directories without modifying them."""
    root = Path(experiments_dir)
    counts = {"total": 0, "passed": 0, "running": 0, "failed": 0}
    recent = []
    databases = set()
    for directory in root.iterdir():
        if not directory.is_dir():
            continue
        run_snapshot = directory / "state.json"
        backlog_snapshot = directory / "backlog_state.json"
        backlog = None
        if run_snapshot.exists():
            snapshot = run_snapshot
            kind = "run"
            status = StateStore(snapshot).inspect().status
        elif backlog_snapshot.exists():
            snapshot = backlog_snapshot
            kind = "backlog"
            backlog = load_json(snapshot.read_text(encoding="utf-8"))
            status = backlog["status"]
        else:
            continue
        category = ("running" if status in {"pending", "running"} else
                    "passed" if status == "passed" else
                    "failed" if status in {"stopped", "failed", "blocked", "escalated"} else None)
        if category is None:
            raise ValidationError(f"{snapshot}: unknown status {status!r}")
        counts["total"] += 1
        counts[category] += 1
        if category != "passed":
            recent.append((snapshot.stat().st_mtime_ns, directory.name,
                           {"directory": directory.name, "kind": kind, "status": status}))
        if records_db is None:
            databases.add((directory / "approvals.sqlite").resolve())
            if backlog is not None:
                ids = [entry.get("run_id") for entry in backlog.get("results", [])
                       if isinstance(entry, dict)]
                ids.append(backlog.get("current_run_id"))
                base = directory.resolve()
                for run_id in ids:
                    if (isinstance(run_id, str) and run_id not in {"", ".", ".."}
                            and Path(run_id).name == run_id):
                        child = (directory / run_id).resolve()
                        if child.parent == base:
                            databases.add((child / "approvals.sqlite").resolve())
    if records_db is not None:
        databases = {Path(records_db).expanduser().resolve()}
    recent.sort(key=lambda item: (-item[0], item[1]))
    return {**counts, "pending_approvals": sum(_pending_approvals(db) for db in databases),
            "recent_items": [item[2] for item in recent[:5]]}


def format_digest(run_dir, *, records_db=None):
    """Format a compact, read-only digest of a run or backlog snapshot."""
    directory = Path(run_dir)
    if not directory.is_dir():
        raise FileNotFoundError(f"directory does not exist: {directory}")
    # Match report's explicit database convention, including errors for missing databases.
    if records_db is not None:
        summarize_records(records_db)

    reasons = []
    estimated = actual = 0.0
    has_estimate = has_actual = False
    pending = 0

    def collect(child, prefix=""):
        nonlocal estimated, actual, has_estimate, has_actual, pending
        pending += _pending_approvals(child / "approvals.sqlite")
        store = StateStore(child / "state.json")
        events = [event.to_dict() for event in store.events()]
        timing, _, _ = _timing_details(events)
        if any(item["event"] == "launch_intent" and item.get("unit_id") is not None
               and type(item.get("data", {}).get("eta_seconds")) in (int, float)
               for item in events):
            estimated += timing["estimated_seconds"]
            has_estimate = True
        if any(item.get("unit_id") is not None
               and isinstance(item.get("data", {}).get("attempt_id"), str)
               and type(item.get("data", {}).get("elapsed_seconds")) in (int, float)
               for item in events):
            actual += timing["elapsed_seconds"]
            has_actual = True
        for item in events:
            if item["event"] in {"worker_failure", "r8_contract_blocked", "integration_blocked",
                                  "partial_integrated", "approval_closed", "admission_blocked"}:
                reason = item.get("data", {}).get("reason")
                if isinstance(reason, str) and reason:
                    text = f"{prefix}{reason}"
                    if text not in reasons:
                        reasons.append(text)

    snapshot = directory / "backlog_state.json"
    if snapshot.exists():
        backlog = load_json(snapshot.read_text(encoding="utf-8"))
        lines = [f"Status: {backlog['status']}",
                 f"Goals: {backlog['total']} total, {backlog['passed']} passed, "
                 f"{backlog['skipped']} skipped, {backlog['failed']} failed"]
        for result in backlog["results"]:
            run_id = result["run_id"]
            error = result.get("error")
            if isinstance(error, str) and error:
                reasons.append(f"{run_id}: {error}")
            # Backlog run IDs are directory names, never paths outside the work directory.
            if isinstance(run_id, str) and run_id not in {"", ".", ".."} and Path(run_id).name == run_id:
                collect(directory / run_id, f"{run_id}: ")
    else:
        try:
            state = StateStore(directory / "state.json").inspect()
        except FileNotFoundError:
            status, counts = "planning", {}
        else:
            status, counts = state.status, Counter(state.unit_statuses.values())
        counts_text = ", ".join(f"{count} {name}" for name, count in sorted(counts.items()))
        lines = [f"Status: {status}", f"Units: {sum(counts.values())} total" +
                 (f", {counts_text}" if counts_text else "")]
        collect(directory)
    if has_estimate or has_actual:
        estimate = f"{estimated:g}" if has_estimate else "unavailable"
        elapsed = f"{actual:g}" if has_actual else "unavailable"
        lines.append(f"Seconds: {estimate} estimated, {elapsed} actual")
    lines.append(f"Pending approvals: {pending}")
    lines.extend(f"Reason: {reason}" for reason in reasons)
    return "\n".join(lines)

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


def summarize_shadow(db_path):
    """Summarize optimizer comparisons and recorded shadow evaluation revisions."""
    database = Path(db_path).expanduser()
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = [(kind, key, json.loads(payload)) for kind, key, payload in db.execute(
                "SELECT kind, id, payload FROM history WHERE kind IN "
                "('optimizer_intent', 'optimizer', 'shadow_plan', 'shadow') ORDER BY rowid")]
        comparisons = {}
        plans = {}
        evidence = []
        sides = []
        for kind, key, value in rows:
            if not isinstance(value, dict):
                raise ValueError("record payload must be an object")
            if kind == "optimizer_intent":
                evaluation_id = value["evaluation_id"]
                comparisons[evaluation_id] = {"evaluation_id": evaluation_id, "intent_id": key,
                                              "intent": value, "before": None, "after": None}
            elif kind == "optimizer":
                sides.append((key, value))
            elif kind == "shadow_plan":
                plans[key] = {"declaration_id": key, "declaration": value, "evaluations": []}
            else:
                evidence.append((key, value))
        # Legacy optimizer payloads may omit identifiers; their stable record IDs
        # still identify sides when an intent supplies the evaluation ID.
        expected = {stable_id("optimizer", (evaluation_id, side)): (evaluation_id, side)
                    for evaluation_id in comparisons for side in ("before", "after")}
        uncorrelated = []
        for key, value in sides:
            identity = expected.get(key)
            if identity is None and value.get("evaluation_id") is not None and value.get("side") in ("before", "after"):
                identity = (value["evaluation_id"], value["side"])
            if identity is None:
                uncorrelated.append({"record_id": key, "payload": value})
                continue
            evaluation_id, side = identity
            comparison = comparisons.setdefault(evaluation_id, {
                "evaluation_id": evaluation_id, "intent_id": None, "intent": None,
                "before": None, "after": None})
            comparison[side] = {"record_id": key, "payload": value}
        for key, value in evidence:
            declaration_id = value.get("declaration_id")
            if declaration_id is None and isinstance(value.get("evaluation_id"), str):
                declaration_id = stable_id("shadow_plan", value["evaluation_id"])
            plan = plans.setdefault(declaration_id, {"declaration_id": declaration_id,
                                                       "declaration": None, "evaluations": []})
            plan["evaluations"].append({"record_id": key, "evaluation_id": value.get("evaluation_id"),
                                        "result": value.get("result"),
                                        "promotion_ready": value.get("result") == "promote",
                                        "matched_group_count": len(value.get("matched_run_ids", [])),
                                        "payload": value})
        candidates = []
        for key in sorted(plans, key=lambda item: item or ""):
            plan = plans[key]
            # Revisions are append-only, so the last recorded result is current.
            latest = plan["evaluations"][-1] if plan["evaluations"] else None
            plan["promotion_ready"] = bool(latest and latest["promotion_ready"])
            candidates.append(plan)
        return {"optimizer_comparisons": [comparisons[key] for key in sorted(comparisons)],
                "uncorrelated_optimizer": sorted(uncorrelated, key=lambda item: item["record_id"]),
                "shadow_candidates": candidates,
                "promotion_ready": any(plan["promotion_ready"] for plan in candidates)}
    except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        raise ValidationError(f"{database}: {exc}") from exc


def calibrate_eta(records_db):
    """Compare launch estimates with the first valid duration for each attempt."""
    database = Path(records_db).expanduser()
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            events = [json.loads(payload) for (payload,) in db.execute(
                "SELECT payload FROM history WHERE kind = 'journal'")]
        for item in events:
            if not isinstance(item["run_id"], str) or type(item["sequence"]) is not int:
                raise ValueError("invalid journal run_id or sequence")
            if not isinstance(item["event"], str) or not isinstance(item.get("data", {}), dict):
                raise ValueError("invalid journal event or data")
        events.sort(key=lambda item: (item["run_id"], item["sequence"]))
        launches = {}
        samples = {}

        def valid_number(value, *, positive=False):
            return (type(value) in (int, float) and math.isfinite(value)
                    and (value > 0 if positive else value >= 0))

        for item in events:
            data = item.get("data", {})
            unit, attempt = item.get("unit_id"), data.get("attempt_id")
            if not isinstance(unit, str) or not unit or not isinstance(attempt, str) or not attempt:
                continue
            key = (item["run_id"], unit, attempt)
            if item["event"] == "launch_intent":
                eta, model, effort = data.get("raw_eta_seconds", data.get("eta_seconds")), data.get("model"), data.get("effort")
                if (valid_number(eta, positive=True) and isinstance(model, str) and model
                        and isinstance(effort, str) and effort):
                    launches.setdefault(key, (eta, model, effort, data.get("repo_key")))
            elapsed = data.get("elapsed_seconds")
            if key in launches and key not in samples and valid_number(elapsed):
                eta, model, effort, repo_key = launches[key]
                samples[key] = (eta, elapsed, model, effort, repo_key)

        def metrics(pairs):
            if not pairs:
                return {"sample_count": 0, "mae_seconds": None,
                        "median_ratio": None, "scaled_mae_seconds": None}
            ratio = statistics.median(elapsed / eta for eta, elapsed in pairs)
            return {"sample_count": len(pairs),
                    "mae_seconds": statistics.mean(abs(eta - elapsed) for eta, elapsed in pairs),
                    "median_ratio": ratio,
                    "scaled_mae_seconds": statistics.mean(
                        abs(eta * ratio - elapsed) for eta, elapsed in pairs)}

        grouped = {}
        by_repo = {}
        for eta, elapsed, model, effort, repo_key in samples.values():
            grouped.setdefault((model, effort), []).append((eta, elapsed))
            if isinstance(repo_key, str) and repo_key:
                by_repo.setdefault((repo_key, model, effort), []).append((eta, elapsed))
        overall = metrics([(eta, elapsed) for eta, elapsed, _, _, _ in samples.values()])
        overall["groups"] = [{"model": model, "effort": effort, **metrics(pairs)}
                             for (model, effort), pairs in sorted(grouped.items())]
        overall["by_repo"] = [{"repo_key": repo_key, "model": model, "effort": effort, **metrics(pairs)}
                              for (repo_key, model, effort), pairs in sorted(by_repo.items())]
        return overall
    except (sqlite3.Error, ValueError, KeyError, TypeError, OverflowError) as exc:
        raise ValidationError(f"{database}: {exc}") from exc


def eta_multiplier(records_db, *, repo_key, model, effort, min_samples=5, clamp=(0.25, 2.0)) -> float:
    """Return the learned multiplier for a repository and worker configuration."""
    if (records_db is None or not Path(records_db).expanduser().exists()
            or any(not isinstance(value, str) or not value for value in (repo_key, model, effort))):
        return 1.0
    for row in calibrate_eta(records_db)["by_repo"]:
        if (row["repo_key"], row["model"], row["effort"]) == (repo_key, model, effort):
            ratio = row["median_ratio"]
            if row["sample_count"] >= min_samples and math.isfinite(ratio) and ratio > 0:
                return float(min(clamp[1], max(clamp[0], ratio)))
            break
    return 1.0



def summarize_history(records_db):
    """Summarize persisted journal runs in insertion recency order."""
    database = Path(records_db).expanduser()
    runs = {}
    reasons = Counter()
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for (payload,) in db.execute(
                    "SELECT payload FROM history WHERE kind = 'journal' ORDER BY rowid DESC"):
                item = json.loads(payload)
                run_id = item["run_id"]
                sequence = item["sequence"]
                if not isinstance(run_id, str) or type(sequence) is not int:
                    raise ValueError("invalid journal run_id or sequence")
                run = runs.setdefault(run_id, {"sequence": -1, "attempts": set(),
                                               "failure_reasons": set(), "events": []})
                run["events"].append(item)
                state = item.get("state_after")
                if state is not None and sequence > run["sequence"]:
                    status = state["status"]
                    units = state["unit_statuses"]
                    if not isinstance(status, str) or not isinstance(units, dict):
                        raise ValueError("invalid journal state")
                    run.update(sequence=sequence, status=status, unit_count=len(units))
                data = item.get("data", {})
                if item["event"] == "launch_intent":
                    attempt = data["attempt_id"]
                    if not isinstance(attempt, str):
                        raise ValueError("journal attempt_id must be a string")
                    run["attempts"].add(attempt)
                if item["event"] in {"worker_failure", "r8_contract_blocked", "integration_blocked"}:
                    reason = data.get("reason")
                    if isinstance(reason, str) and reason:
                        reasons[reason] += 1
                        run["failure_reasons"].add(reason)
        summaries = [{"run_id": run_id, "status": run["status"],
                      "unit_count": run["unit_count"], "attempt_count": len(run["attempts"]),
                      "failure_reasons": sorted(run["failure_reasons"]),
                      "timing": _timing(run["events"])[0]}
                     for run_id, run in runs.items()]
        counts = dict(Counter(run["status"] for run in summaries))
        return {"total_runs": len(summaries), "runs": summaries, "counts_by_status": counts,
                "top_failure_reasons": [{"reason": reason, "count": count}
                                        for reason, count in sorted(reasons.items(),
                                                                    key=lambda pair: (-pair[1], pair[0]))]}
    except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        raise ValidationError(f"{database}: {exc}") from exc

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
