"""Opt-in, bounded Duty A comparisons against a named baseline."""

from __future__ import annotations

import fcntl
import math
import multiprocessing
import os
import signal
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .records import Records, stable_id
from .schema import ValidationError


@dataclass(frozen=True)
class Comparison:
    name: str
    baseline: str
    candidate: str
    measures: tuple[str, ...]
    timeout_seconds: float = 30
    cadence_seconds: float | None = None
    pre_run: bool = False

    def __post_init__(self):
        durations = (self.timeout_seconds,) if self.cadence_seconds is None else (
            self.timeout_seconds, self.cadence_seconds)
        if (not self.measures or not all(isinstance(value, str) and value
                                        for value in (self.name, self.baseline, self.candidate, *self.measures))
                or self.baseline == self.candidate or len(set(self.measures)) != len(self.measures)
                or any(type(value) not in (float, int) or not math.isfinite(value) or value <= 0
                       for value in durations)):
            raise ValidationError("invalid optimizer comparison")


def _evaluate(send, evaluator, variant, measures):
    os.setsid()
    try:
        values = evaluator(variant, measures)
        if (not isinstance(values, dict) or set(values) != set(measures)
                or any(type(value) not in (float, int) or not math.isfinite(value)
                       for value in values.values())):
            raise ValidationError("evaluation returned incomplete or invalid measures")
        send.send({"status": "passed", "outcomes": values})
    except Exception as exc:
        send.send({"status": "failed", "evidence": f"{type(exc).__name__}: {exc}"})
    finally:
        send.close()
        os.killpg(os.getpid(), signal.SIGKILL)


def _bounded(evaluator, variant, measures, seconds):
    context = multiprocessing.get_context("fork")
    receive, send = context.Pipe(duplex=False)
    worker = context.Process(target=_evaluate, args=(send, evaluator, variant, measures))
    worker.start()
    send.close()
    try:
        if receive.poll(seconds):
            try:
                return receive.recv()
            except EOFError:
                return {"status": "failed", "evidence": "evaluation exited without outcomes"}
        return {"status": "failed", "evidence": "evaluation timed out"}
    finally:
        receive.close()
        try:
            os.killpg(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            if worker.is_alive():
                worker.kill()
        worker.join()
        worker.close()


def optimize(records: Records, comparison: Comparison, evaluate: Callable, *, run_id: str,
             now: datetime, inputs=None):
    """Run at most one pair per opted-in run or fixed UTC cadence window."""
    if not (comparison.pre_run or comparison.cadence_seconds):
        return ()
    if now.tzinfo is None:
        raise ValidationError("optimizer time requires a UTC offset")
    window = ("run", run_id) if comparison.pre_run else (
        "cadence", comparison.cadence_seconds, math.floor(now.timestamp() / comparison.cadence_seconds))
    identity = [comparison.name, window]
    evaluation_id = stable_id("comparison", identity)
    path = records.path.with_name(f"{records.path.name}.optimizer.lock")
    with path.open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan = {"evaluation_id": evaluation_id, "name": comparison.name,
                "baseline": comparison.baseline, "candidate": comparison.candidate,
                "measures": comparison.measures, "inputs": inputs,
                "timeout_seconds": comparison.timeout_seconds}
        records.add("optimizer_intent", evaluation_id, plan)
        return tuple(
            _side(records, evaluation_id, side, variant, plan, evaluate, comparison)
            for side, variant in (("before", comparison.baseline), ("after", comparison.candidate))
        )


def _side(records, evaluation_id, side, variant, plan, evaluate, comparison):
    identity = (evaluation_id, side)
    key = stable_id("optimizer", identity)
    if records.get(key) is not None:
        return key
    result = _bounded(evaluate, variant, comparison.measures, comparison.timeout_seconds)
    return records.add("optimizer", identity, {**plan, "side": side, "variant": variant, **result})
