"""Immutable evidence, cited inference revisions, and per-goal decisions."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from .schema import DecisionPolicy, InferenceEntry, ValidationError
from .seeds import WORKER_SEEDS


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def stable_id(kind: str, identity) -> str:
    return f"{kind}-{hashlib.sha256(_json(identity).encode()).hexdigest()}"


class Records:
    """Store append-only JSON values with replay-safe natural identities."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS history (
                kind TEXT NOT NULL, id TEXT PRIMARY KEY, payload TEXT NOT NULL)""")

    def add_many(self, kind, entries):
        ids = []
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for identity, value in entries:
                item_id = stable_id(kind, identity)
                payload = _json(value)
                db.execute("INSERT OR IGNORE INTO history VALUES (?, ?, ?)", (kind, item_id, payload))
                saved, = db.execute("SELECT payload FROM history WHERE id = ?", (item_id,)).fetchone()
                if saved != payload:
                    raise ValidationError(f"immutable record disagrees with replay: {item_id}")
                ids.append(item_id)
        return tuple(ids)

    def add(self, kind, identity, value) -> str:
        return self.add_many(kind, ((identity, value),))[0]

    def get(self, item_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT payload FROM history WHERE id = ?", (item_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def items(self, kind):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT id, payload FROM history WHERE kind = ? ORDER BY id", (kind,))
            return tuple((key, json.loads(value)) for key, value in rows)

    def ingest_journal(self, store):
        events = tuple(store.events())
        ids = self.add_many("journal", (
            ((event.run_id, event.sequence), event.to_dict()) for event in events
        ))
        stopped = set()
        for event, record_id in zip(events, ids):
            attempt = (event.unit_id, event.data.get("attempt_id"))
            if event.event == "stop_intent":
                stopped.add(attempt)
            elif event.event == "worker_failure" and attempt in stopped:
                continue
            elif event.event not in {"worker_failure", "final_acceptance_failed",
                                     "final_acceptance", "no_candidate_passed",
                                     "integration_blocked", "r8_contract_blocked",
                                     "invalid_write", "missing_eta", "admission_blocked"}:
                continue
            if event.event == "final_acceptance" and event.data.get("passed") is not False:
                continue
            if event.event == "admission_blocked" and (event.state_after is None or
                    event.state_after.unit_statuses.get(event.unit_id) != "failed"):
                continue
            reason = event.data.get("reason") or event.data.get("evidence") or event.event
            eta_timeout = event.event == "stop_intent" and reason == "ETA deadline exceeded"
            entry = InferenceEntry(stable_id("failure", (event.run_id, event.sequence)),
                                   f"Run {event.run_id} observed {reason}", (record_id,),
                                   event.timestamp, 0.5)
            signals = ({tradeoff: {"eta_multiplier": 1.75}
                        for tradeoff in ("fast", "balanced", "cheap")}
                       if eta_timeout else {})
            self.revise(entry, signals=signals)
        return ids

    def ingest_optimizer(self, evaluation_id, before, after):
        return self.add_many("optimizer", (
            ((evaluation_id, "before"), before), ((evaluation_id, "after"), after),
        ))

    def revise(self, entry: InferenceEntry, *, signals=None) -> str:
        """Append a claim revision and optional signals consumed by policy."""
        signals = {} if signals is None else signals
        if not isinstance(signals, dict):
            raise ValidationError("inference signals must map tradeoffs to policy fields")
        for tradeoff, changes in signals.items():
            if not isinstance(changes, dict) or "tradeoff" in changes:
                raise ValidationError("inference signals must contain policy field updates")
            try:
                replace(DecisionPolicy(tradeoff), **changes)
            except TypeError as exc:
                raise ValidationError("unknown inference policy field") from exc
        self._check_citations(entry.record_ids)
        value = {"entry": entry.to_dict(), "signals": signals}
        return self.add("inference", value, value)

    def contradict(self, inference_id, record_ids, *, observed_at):
        record_ids = tuple(sorted(set(record_ids)))
        self._check_citations(record_ids)
        if not record_ids or not any(
            item["entry"]["inference_id"] == inference_id for _, item in self.items("inference")
        ):
            raise ValidationError("contradiction requires an existing inference and evidence")
        _time(observed_at)
        value = {"inference_id": inference_id, "record_ids": record_ids, "at": observed_at}
        return self.add("contradiction", value, value)

    def _check_citations(self, record_ids):
        evidence = {key for kind in ("journal", "optimizer", "observation")
                    for key, _ in self.items(kind)}
        if set(record_ids) - evidence:
            raise ValidationError("inference cites missing or non-evidence records")

    def inferences(self, *, as_of, half_life_days=30, minimum_weight=0.25):
        if (not math.isfinite(half_life_days) or half_life_days <= 0
                or not 0 <= minimum_weight <= 1):
            raise ValidationError("invalid inference decay parameters")
        now = _time(as_of)
        latest = {}
        for revision, item in self.items("inference"):
            entry = InferenceEntry.from_dict(item["entry"])
            updated = _time(entry.updated_at)
            key = (updated, revision)
            if updated <= now and (entry.inference_id not in latest
                                   or key > latest[entry.inference_id][0]):
                latest[entry.inference_id] = key, entry, item["signals"]
        contradictions = self.items("contradiction")
        result = []
        for (updated, revision), entry, signals in latest.values():
            opposing = {record for _, item in contradictions
                        if item["inference_id"] == entry.inference_id
                        and updated < _time(item["at"]) <= now
                        for record in item["record_ids"]}
            opposing -= set(entry.record_ids)
            age = (now - updated).total_seconds() / 86400
            weight = entry.confidence * 2 ** (-age / half_life_days - len(opposing))
            status = "stale" if entry.status == "active" and weight < minimum_weight else entry.status
            result.append(WeightedInference(revision, replace(entry, status=status), weight,
                                            tuple(sorted(opposing)), signals))
        return tuple(sorted(result, key=lambda item: item.entry.inference_id))

    def decide(self, goal, *, as_of):
        decision = map_decision(goal.tradeoff, self.inferences(as_of=as_of))
        value = {"goal_id": goal.goal_id, "goal": goal.to_dict(), "policy": decision.policy.to_dict(),
                 "cohorts": decision.cohorts, "inference_ids": decision.inference_ids}
        return self.add("decision", value, value), decision

    def declare_shadow(self, evaluation_id, criteria, *, minimum_samples=5, minimum_gain=0.01):
        if (not criteria or not math.isfinite(minimum_gain) or minimum_gain <= 0
                or type(minimum_samples) is not int or minimum_samples < 2
                or any(direction not in {"lower", "higher"} for direction in criteria.values())):
            raise ValidationError("invalid shadow promotion criteria")
        return self.add("shadow_plan", evaluation_id, {
            "criteria": criteria, "minimum_samples": minimum_samples, "minimum_gain": minimum_gain,
            "comparators": ("day_one", "inference_guided"),
        })

    def evaluate_shadow(self, evaluation):
        declaration = stable_id("shadow_plan", evaluation.evaluation_id)
        expected = {"criteria": evaluation.criteria, "minimum_samples": evaluation.minimum_samples,
                    "minimum_gain": evaluation.minimum_gain,
                    "comparators": ["day_one", "inference_guided"]}
        if self.get(declaration) != expected:
            raise ValidationError("shadow evaluation must use predeclared promotion criteria")

        completed = {item["run_id"]: item["state_after"]["goal_id"]
                     for _, item in self.items("journal")
                     if item["event"] in {"final_acceptance", "no_candidate_passed"}}
        matched = tuple(run_id for group in evaluation.matched_run_ids for run_id in group)
        comparable = (evaluation.real_runs
                      and len(evaluation.matched_run_ids) >= evaluation.minimum_samples
                      and len(set(matched)) == len(matched)
                      and set(matched) == set(evaluation.run_ids)
                      and all(len(group) == 3 and all(run_id in completed for run_id in group)
                              and len({completed[run_id] for run_id in group}) == 1
                              for group in evaluation.matched_run_ids))
        measures = (evaluation.candidate, evaluation.day_one, evaluation.inference_guided)
        if any(set(row) != set(evaluation.criteria) or any(
                not math.isfinite(value) for value in row.values()) for row in measures):
            raise ValidationError("shadow evaluation requires complete finite measures")
        promote = comparable and all(
            all((baseline[name] - value if evaluation.criteria[name] == "lower"
                 else value - baseline[name]) >= evaluation.minimum_gain
                for name, value in evaluation.candidate.items())
            for baseline in measures[1:]
        )
        result = ("promote" if promote else "drop") if comparable else "shadow"
        payload = {**vars(evaluation), "result": result, "declaration_id": declaration}
        # Keep revisions as matched samples arrive or journal evidence is ingested.
        return self.add("shadow", payload, payload), result


def _time(value):
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValidationError("timestamp requires a UTC offset")
    return instant


@dataclass(frozen=True)
class WeightedInference:
    revision_id: str
    entry: InferenceEntry
    weight: float
    contradiction_ids: tuple[str, ...]
    signals: dict


@dataclass(frozen=True)
class Decision:
    policy: DecisionPolicy
    cohorts: tuple[tuple[str, str, str], ...]
    inference_ids: tuple[str, ...]


def map_decision(tradeoff, inferences=()) -> Decision:
    """Use the strongest active signal for each supported policy field."""
    policy = replace(DecisionPolicy(tradeoff),
                     worker_count={"fast": 4, "balanced": 3, "cheap": 1}[tradeoff])
    used = set()
    updates = {}
    allowed = {"worker_count", "model", "effort", "eta_multiplier",
               "eta_allowance_seconds", "integration_wave"}
    for item in sorted(inferences, key=lambda item: (-item.weight, item.revision_id)):
        if item.entry.status != "active":
            continue
        signals = item.signals.get(tradeoff, {})
        for name in sorted(allowed.intersection(signals) - updates.keys()):
            updates[name] = signals[name]
            used.add(item.revision_id)
    policy = replace(policy, **updates)
    cohorts = (("standard", policy.model, policy.effort),
               ("dense", WORKER_SEEDS[1].model, WORKER_SEEDS[1].effort),
               ("exploratory", WORKER_SEEDS[3].model, WORKER_SEEDS[3].effort))
    return Decision(policy, cohorts, tuple(sorted(used)))


@dataclass(frozen=True)
class ShadowEvaluation:
    evaluation_id: str
    criteria: dict[str, str]
    candidate: dict[str, float]
    day_one: dict[str, float]
    inference_guided: dict[str, float]
    run_ids: tuple[str, ...]
    real_runs: bool = False
    minimum_samples: int = 5
    minimum_gain: float = 0.01
    matched_run_ids: tuple[tuple[str, str, str], ...] = ()
