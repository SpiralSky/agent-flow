"""Version 1 value objects and strict JSON decoding."""

from __future__ import annotations

import json
import keyword
import math
import re
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from pathlib import PurePosixPath, PureWindowsPath
from types import UnionType
from typing import Literal, get_args, get_origin, get_type_hints


class ValidationError(ValueError):
    """Invalid or unsupported input data."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def load_json(text: str):
    def reject_constant(value):
        raise ValidationError(f"invalid JSON constant: {value}")

    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=reject_constant)


def _decode(value, annotation, location, *, wire):
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Literal:
        if any(type(value) is type(item) and value == item for item in args):
            return value
    elif origin is UnionType:
        for option in args:
            try:
                return _decode(value, option, location, wire=wire)
            except ValidationError:
                continue
    elif origin is tuple:
        if type(value) is (list if wire else tuple):
            return tuple(_decode(item, args[0], f"{location}[{i}]", wire=wire)
                         for i, item in enumerate(value))
    elif origin is dict:
        if type(value) is dict:
            return {_decode(key, args[0], location, wire=wire):
                    _decode(item, args[1], f"{location}.{key}", wire=wire)
                    for key, item in value.items()}
    elif isinstance(annotation, type) and issubclass(annotation, JsonModel):
        if wire:
            return annotation.from_dict(value, location=location)
        if type(value) is annotation:
            return value
    elif annotation is float and type(value) in (int, float):
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    elif type(value) is annotation:
        if annotation is not str or value.strip():
            return value
    raise ValidationError(f"{location}: expected {annotation}")


class JsonModel:
    def __post_init__(self):
        for name, annotation in get_type_hints(type(self)).items():
            _decode(getattr(self, name), annotation, f"{type(self).__name__}.{name}", wire=False)
        self.validate()

    def validate(self):
        """Check invariants beyond field types."""

    @classmethod
    def from_dict(cls, data: dict, *, location: str = ""):
        location = location or cls.__name__
        if type(data) is not dict:
            raise ValidationError(f"{location}: expected an object")
        hints = get_type_hints(cls)
        unknown = data.keys() - hints.keys()
        if unknown:
            raise ValidationError(f"{location}: unknown fields {sorted(map(str, unknown))}")
        kwargs = {name: _decode(value, hints[name], f"{location}.{name}", wire=True)
                  for name, value in data.items()}
        try:
            return cls(**kwargs)
        except TypeError as exc:
            required = [item.name for item in fields(cls) if item.name not in kwargs]
            raise ValidationError(f"{location}: {exc} (omitted fields: {required})") from exc

    @classmethod
    def from_json(cls, text: str):
        return cls.from_dict(load_json(text))

    def to_dict(self) -> dict:
        # Round-trip the dataclass representation to make tuples into JSON arrays.
        return json.loads(self.to_json())

    def to_json(self) -> str:
        def omit_unset_wave(items):
            return {key: value for key, value in items
                    if (key != "integration_wave" or value is not None)
                    and (key != "verify_cmd" or value is not None)
                    and (key != "allow_empty" or value is not False)}

        return json.dumps(asdict(self, dict_factory=omit_unset_wave),
                          allow_nan=False, sort_keys=True)


def require_repo_path(path: str) -> None:
    posix = PurePosixPath(path)
    if (path == "." or posix.is_absolute() or posix.as_posix() != path
            or ".." in posix.parts or PureWindowsPath(path).drive
            or "\\" in path or any(ord(char) < 32 for char in path)
            or any(part.casefold() in {".git", ".steward"} for part in posix.parts)):
        raise ValidationError(f"expected a canonical repository-relative file path: {path!r}")


def _distinct(values, label):
    if len(set(values)) != len(values):
        raise ValidationError(f"{label}: duplicate entries")


def _timestamp(value: str):
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("expected an ISO 8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValidationError("timestamp requires a UTC offset")


def _identifier(value: str):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValidationError(f"invalid identifier: {value!r}")


Tradeoff = Literal["fast", "balanced", "cheap"]
Mode = Literal["merge_all", "pick_best"]
ResourceClass = Literal["light", "heavy"]
UnitStatus = Literal["pending", "running", "passed", "failed",
                     "blocked_contract_mismatch", "escalated", "skipped"]
RunStatus = Literal["pending", "running", "passed", "failed", "blocked", "escalated"]
Scalar = str | bool | int | float | None


@dataclass(frozen=True)
class Goal(JsonModel):
    goal_id: str
    objective: str
    acceptance_criteria: tuple[str, ...] = ()
    tradeoff: Tradeoff = "balanced"
    source: Literal["unstructured", "structured"] = "unstructured"

    def validate(self):
        _identifier(self.goal_id)
        _distinct(self.acceptance_criteria, "acceptance_criteria")
        if self.source == "structured" and not self.acceptance_criteria:
            raise ValidationError("structured goals require acceptance_criteria")


@dataclass(frozen=True)
class FileSlice(JsonModel):
    path: str
    start_line: int = 1
    end_line: int | None = None

    def validate(self):
        require_repo_path(self.path)
        if self.start_line < 1 or (self.end_line is not None and self.end_line < self.start_line):
            raise ValidationError("file slice uses a positive, inclusive line range")


@dataclass(frozen=True)
class ContractSpec(JsonModel):
    path: str
    provides: tuple[str, ...] = ()

    def validate(self):
        require_repo_path(self.path)
        if not self.path.endswith(".py"):
            raise ValidationError("contract path must end in .py")
        _distinct(self.provides, "provides")
        for symbol in self.provides:
            parts = symbol.split(".")
            if len(parts) > 2 or any(not part.isidentifier() or keyword.iskeyword(part)
                                     for part in parts):
                raise ValidationError(f"expected Name or Class.method: {symbol!r}")


@dataclass(frozen=True)
class TaskUnit(JsonModel):
    unit_id: str
    objective: str
    write_files: tuple[str, ...]
    read_files: tuple[FileSlice, ...] = ()
    contracts: tuple[ContractSpec, ...] = ()
    depends_on: tuple[str, ...] = ()
    model: str | None = None
    effort: Literal["low", "medium", "high", "xhigh"] = "low"
    resource_class: ResourceClass = "light"
    tags: dict[str, str] = field(default_factory=dict)
    eta_seconds: float | None = None
    integration_wave: int | None = None
    allow_empty: bool = False
    verify_cmd: str | None = None

    def validate(self):
        _identifier(self.unit_id)
        for path in self.write_files:
            require_repo_path(path)
        _distinct(self.write_files, "write_files")
        _distinct(self.read_files, "read_files")
        _distinct(tuple(contract.path for contract in self.contracts), "contract paths")
        _distinct(self.depends_on, "depends_on")
        for dependency in self.depends_on:
            _identifier(dependency)
        if self.tags:
            allowed = {"complexity", "coupling", "test_weight", "domain"}
            if not 3 <= len(self.tags) <= 4 or self.tags.keys() - allowed:
                raise ValidationError("tags require 3–4 of complexity, coupling, test_weight, domain")
            if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", value) for value in self.tags.values()):
                raise ValidationError("tag values must be compact labels")
        if self.eta_seconds is not None and self.eta_seconds <= 0:
            raise ValidationError("eta_seconds must be positive")
        if self.integration_wave is not None and self.integration_wave < 0:
            raise ValidationError("integration_wave must be nonnegative")


@dataclass(frozen=True)
class PlanManifest(JsonModel):
    goal: Goal
    units: tuple[TaskUnit, ...]
    active_rules: tuple[str, ...]
    mode: Mode = "merge_all"
    schema_version: Literal[1] = 1

    def validate(self):
        if not self.units:
            raise ValidationError("manifest requires at least one unit")
        if not 3 <= len(self.active_rules) <= 5:
            raise ValidationError("manifest requires 3–5 active rules")
        _distinct(self.active_rules, "active_rules")
        ids = {unit.unit_id for unit in self.units}
        if len(ids) != len(self.units):
            raise ValidationError("duplicate unit IDs")
        for unit in self.units:
            if set(unit.depends_on) - ids:
                raise ValidationError(f"{unit.unit_id}: unknown dependencies")
        try:
            TopologicalSorter({unit.unit_id: unit.depends_on for unit in self.units}).prepare()
        except CycleError as exc:
            raise ValidationError("unit dependencies contain a cycle") from exc
        if self.mode == "pick_best" and (len(self.units) < 2 or any(u.depends_on for u in self.units)):
            raise ValidationError("pick_best requires at least two independent candidates")


@dataclass(frozen=True)
class WorkerSeed(JsonModel):
    model: str
    effort: Literal["low", "medium", "high", "xhigh"]
    profiles: tuple[str, ...]
    eta_seconds: float | None = None
    max_concurrent: int | None = None
    evidence: str = "Clean Exp 1–1D"

    def validate(self):
        if not self.profiles:
            raise ValidationError("worker requires at least one profile")
        _distinct(self.profiles, "worker profiles")
        if self.eta_seconds is not None and self.eta_seconds <= 0:
            raise ValidationError("worker ETA must be positive")
        if self.max_concurrent is not None and self.max_concurrent < 1:
            raise ValidationError("max_concurrent must be positive")


@dataclass(frozen=True)
class RunState(JsonModel):
    run_id: str
    goal_id: str
    unit_statuses: dict[str, UnitStatus]
    status: RunStatus = "pending"
    event_sequence: int = 0
    schema_version: Literal[1] = 1

    def validate(self):
        _identifier(self.run_id)
        _identifier(self.goal_id)
        for unit_id in self.unit_statuses:
            _identifier(unit_id)
        if self.event_sequence < 0:
            raise ValidationError("event_sequence cannot be negative")

    @classmethod
    def for_manifest(cls, run_id: str, manifest: PlanManifest) -> RunState:
        return cls(run_id, manifest.goal.goal_id, {unit.unit_id: "pending" for unit in manifest.units})


@dataclass(frozen=True)
class TelemetryRecord(JsonModel):
    run_id: str
    sequence: int
    timestamp: str
    event: str
    unit_id: str | None = None
    data: dict[str, Scalar] = field(default_factory=dict)
    state_after: RunState | None = None
    schema_version: Literal[1] = 1

    def validate(self):
        _identifier(self.run_id)
        _identifier(self.event)
        _timestamp(self.timestamp)
        if self.unit_id is not None:
            _identifier(self.unit_id)
        if self.sequence < 1:
            raise ValidationError("sequence must be positive")
        if self.state_after is not None:
            if self.state_after.run_id != self.run_id or self.state_after.event_sequence != self.sequence:
                raise ValidationError("state_after must match the record run and sequence")
            if self.unit_id is not None and self.unit_id not in self.state_after.unit_statuses:
                raise ValidationError("event unit is missing from state_after")


@dataclass(frozen=True)
class InferenceEntry(JsonModel):
    inference_id: str
    claim: str
    record_ids: tuple[str, ...]
    updated_at: str
    confidence: float
    status: Literal["active", "stale", "retired"] = "active"

    def validate(self):
        _identifier(self.inference_id)
        _timestamp(self.updated_at)
        if not self.record_ids:
            raise ValidationError("inference requires record citations")
        _distinct(self.record_ids, "record_ids")
        if not 0 <= self.confidence <= 1:
            raise ValidationError("confidence must be between 0 and 1")


@dataclass(frozen=True)
class DecisionPolicy(JsonModel):
    tradeoff: Tradeoff
    worker_count: int = 4
    model: str = "gpt-6.1-terra"
    effort: Literal["low", "medium", "high", "xhigh"] = "low"
    eta_multiplier: float = 1.5
    eta_allowance_seconds: float = 30
    integration_wave: bool = False

    def validate(self):
        if self.worker_count < 1 or self.eta_multiplier < 1 or self.eta_allowance_seconds < 0:
            raise ValidationError("invalid worker count or ETA allowance")

    def deadline_seconds(self, eta_seconds: float) -> float:
        eta = _decode(eta_seconds, float, "eta_seconds", wire=False)
        if eta <= 0:
            raise ValidationError("eta_seconds must be positive")
        return self.eta_multiplier * eta + self.eta_allowance_seconds
