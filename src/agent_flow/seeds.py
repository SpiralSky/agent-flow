"""Provisional priors from the supplied Clean Exp 1–1D summary."""

from .schema import DecisionPolicy, TaskUnit, WorkerSeed

PLANNER_MODEL = "gpt-6.2-sol"
PLANNER_EFFORT = "low"
PLANNING_SECONDS = 120
DEFAULT_WAVES = 1
WAVE_WALL_SECONDS = (240, 276)
WAVE_EQUIVALENT_TOKENS = (329_000, 335_000)
ETA_MAPE_PERCENT = (220, 31)

WORKER_SEEDS = (
    WorkerSeed("gpt-6.1-terra", "low", ("fast", "standard"), eta_seconds=103),
    WorkerSeed("gpt-6.2-sol", "low", ("math", "trees", "multi-invariant")),
    WorkerSeed("gpt-6.1-sol", "low", ("general",), max_concurrent=4),
    WorkerSeed("gpt-6-luna", "low", ("exploratory",)),
)
BASELINE_POLICY = DecisionPolicy("balanced")


def worker_seed(model: str, effort: str = "low") -> WorkerSeed | None:
    return next((seed for seed in WORKER_SEEDS if (seed.model, seed.effort) == (model, effort)), None)


def eta_prior_seconds(unit: TaskUnit) -> float | None:
    """Resolve a plan ETA first, then a measured applicable worker prior."""
    if unit.eta_seconds is not None:
        return unit.eta_seconds
    model = unit.model
    if model is None:
        domain = unit.tags.get("domain")
        complexity = unit.tags.get("complexity")
        dense = domain in WORKER_SEEDS[1].profiles or complexity in {"dense", "high"}
        model = "gpt-6.2-sol" if dense else BASELINE_POLICY.model
    seed = worker_seed(model, unit.effort)
    return seed.eta_seconds if seed is not None else None
