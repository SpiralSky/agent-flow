"""Public goal intake, coupled planning, execution, and final acceptance."""

from __future__ import annotations

import fcntl
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ._worker import atomic_json
from .optimizer import Comparison, optimize
from .records import Decision, Records
from .report import eta_multiplier
from .runner import RunResult, Runner, _read
from .schema import DecisionPolicy, Goal, PlanManifest, ValidationError


def intake(request, *, goal_id=None, acceptance_criteria=(), tradeoff="balanced") -> Goal:
    if isinstance(request, Goal):
        goal = request
    elif isinstance(request, str):
        goal = Goal(goal_id, request, tuple(acceptance_criteria), tradeoff)
    elif isinstance(request, dict):
        goal = Goal.from_dict({"source": "structured", **request})
    else:
        raise ValidationError("goal request must be notes, a Goal, or a structured request")
    if not goal.acceptance_criteria:
        raise ValidationError("resolve goal acceptance criteria before dispatch")
    return goal


@dataclass(frozen=True)
class ManagedResult:
    run: RunResult
    decision_id: str
    record_ids: tuple[str, ...]
    optimizer_record_ids: tuple[str, ...]


def _safe_eta_multiplier(records_db, repo_key, model, effort):
    try:
        return eta_multiplier(records_db, repo_key=repo_key, model=model, effort=effort)
    except (ValidationError, OSError):
        return 1.0


def run_goal(repo, run_dir, run_id, request, *, planner, processes, verify,
             goal_id=None, acceptance_criteria=(), tradeoff="balanced",
             records: Records | None = None, comparison: Comparison | None = None, evaluate=None,
             now=lambda: datetime.now(UTC), on_manifest=None,
             extra_env: dict[str, str] | None = None, **runner_options) -> ManagedResult:
    """Run a goal using a callable planner (goal, decision) or a frozen manifest.

    The verifier is an explicit, local callback (checkout, manifest) returning
    Verification. Candidate score is highest-first with unit ID breaking ties.
    Planning and verification callbacks may be replayed after interruption.
    """
    goal = intake(request, goal_id=goal_id, acceptance_criteria=acceptance_criteria, tradeoff=tradeoff)
    directory = Path(run_dir).resolve()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    evidence = records if records is not None else Records(directory / "records.sqlite")
    plan_path = directory / "intake.json"
    with (directory / "manager.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = _read(plan_path)
        if saved is None:
            decision_id, decision = evidence.decide(goal, as_of=now().isoformat())
            manifest = planner(goal, decision) if callable(planner) else planner
            if not isinstance(manifest, PlanManifest) or manifest.goal != goal:
                raise ValidationError("coupled plan must preserve the intake goal")
            saved = {"run_id": run_id, "goal": goal.to_dict(), "manifest": manifest.to_dict(),
                     "decision_id": decision_id, "policy": decision.policy.to_dict(),
                     "cohorts": decision.cohorts, "inference_ids": decision.inference_ids}
            atomic_json(plan_path, saved)
        else:
            if saved["run_id"] != run_id or saved["goal"] != goal.to_dict():
                raise ValidationError("run intake is immutable")
            manifest = PlanManifest.from_dict(saved["manifest"])
            if isinstance(planner, PlanManifest) and manifest != planner:
                raise ValidationError("run plan is immutable")
            if evidence.get(saved["decision_id"]) is None:
                raise ValidationError("saved run decision is absent from Records")
            decision_id = saved["decision_id"]
            decision = Decision(DecisionPolicy.from_dict(saved["policy"]),
                                tuple(tuple(cohort) for cohort in saved["cohorts"]),
                                tuple(saved["inference_ids"]))
        if on_manifest is not None:
            on_manifest(manifest)
        optimizer_ids = tuple(saved.get("optimizer_record_ids", ()))
        if (comparison is not None and (comparison.pre_run or comparison.cadence_seconds)
                and not optimizer_ids and not (directory / "plan.json").exists()):
            if evaluate is None:
                raise ValidationError("opted-in optimizer requires an evaluator")
            optimizer_ids = optimize(evidence, comparison, evaluate, run_id=run_id, now=now(),
                                     inputs={"goal_id": goal.goal_id, "decision_id": decision_id})
            atomic_json(plan_path, {**saved, "optimizer_record_ids": optimizer_ids})
    if "eta_scale" not in runner_options and "eta_calibrator" not in runner_options:
        runner_options["eta_scale"] = lambda repo_key, model, effort: _safe_eta_multiplier(
            evidence.path, repo_key, model, effort)
    # The runner independently serializes execution and checks the frozen plan.
    runner = Runner(repo, directory, manifest, run_id, processes, verify,
                    policy=decision.policy, run_context={"decision_id": decision_id},
                    extra_env=extra_env, **runner_options)
    try:
        result = runner.run()
    finally:
        record_ids = evidence.ingest_journal(runner.store)
    return ManagedResult(result, decision_id, record_ids, optimizer_ids)
