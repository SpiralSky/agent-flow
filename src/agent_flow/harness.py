"""Deterministic preparation and checks for a local worker."""

from __future__ import annotations

import ast
import os
import py_compile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from tokenize import open as open_python

from .schema import ContractSpec, FileSlice, ResourceClass, TaskUnit, ValidationError, require_repo_path

MEMORY_KIB = {"light": 512 * 1024, "heavy": 4 * 1024 * 1024}
HEAVY_HIGH_KIB = 8 * 1024 * 1024

R8 = """R8 Worker Contingency Playbook
1. If a safe local workaround stays within owned files and preserves the contract,
   adapt and emit plan_deviation with evidence.
2. If the contract breaks or an unowned file must change, leave any independent passing work in the working tree (the harness captures and commits it; do not run git commit),
   mark only this unit blocked_contract_mismatch with evidence,
   and exit cleanly.
3. If a security, sudo, external-action, or paid-spend boundary is reached,
   hard stop and escalate before taking the action.
Report these events as standalone JSON lines with "event" and "reason" fields.
Use "scope" for a boundary and "partial_paths" for independently passing
files in a contract mismatch."""


@dataclass(frozen=True)
class Admission:
    available_kib: int
    required_kib: int

    @property
    def admitted(self) -> bool:
        return self.available_kib >= self.required_kib


def mem_available_kib(meminfo: str | Path = "/proc/meminfo") -> int:
    for line in Path(meminfo).read_text(encoding="ascii").splitlines():
        name, _, value = line.partition(":")
        if name == "MemAvailable":
            parts = value.split()
            if len(parts) == 2 and parts[0].isascii() and parts[0].isdigit() and parts[1] == "kB":
                return int(parts[0])
            break
    raise ValidationError("missing or invalid MemAvailable in meminfo")


def check_admission(
    resource_class: ResourceClass,
    *,
    meminfo: str | Path = "/proc/meminfo",
    heavy_kib: int = MEMORY_KIB["heavy"],
    reserved_kib: int = 0,
) -> Admission:
    if resource_class not in MEMORY_KIB:
        raise ValidationError(f"unknown worker resource class: {resource_class}")
    if type(heavy_kib) is not int or not MEMORY_KIB["heavy"] <= heavy_kib <= HEAVY_HIGH_KIB:
        raise ValidationError("heavy admission requires 4–8 GiB")
    if type(reserved_kib) is not int or reserved_kib < 0:
        raise ValidationError("reserved_kib must be a nonnegative integer")
    threshold = heavy_kib if resource_class == "heavy" else MEMORY_KIB["light"]
    return Admission(mem_available_kib(meminfo), threshold + reserved_kib)


def build_codex_home(parent: str | Path) -> Path:
    """Create a private empty directory under a caller-owned worker root."""
    return Path(tempfile.mkdtemp(prefix="codex-home-", dir=Path(parent).resolve()))


def worker_environment(codex_home: Path, *, launcher_path: str = os.defpath) -> dict[str, str]:
    """Build an explicit environment for the local launcher."""
    home = str(codex_home.resolve())
    return {
        "CODEX_HOME": home,
        "HOME": home,
        "XDG_CONFIG_HOME": str(Path(home) / "config"),
        "XDG_DATA_HOME": str(Path(home) / "data"),
        "XDG_CACHE_HOME": str(Path(home) / "cache"),
        "XDG_STATE_HOME": str(Path(home) / "state"),
        "PATH": launcher_path,
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def repository_file(repo: str | Path, path: str) -> Path:
    require_repo_path(path)
    root = Path(repo).resolve(strict=True)
    target = (root / path).resolve(strict=True)
    if not target.is_relative_to(root):
        raise ValidationError(f"path escapes the repository: {path!r}")
    require_repo_path(target.relative_to(root).as_posix())
    if not target.is_file():
        raise ValidationError(f"expected a regular repository file: {path!r}")
    return target


def _read_slice(repo: str | Path, spec: FileSlice) -> tuple[str, bool]:
    with repository_file(repo, spec.path).open(encoding="utf-8", newline="") as source:
        lines = source.readlines()
    end = len(lines) if spec.end_line is None else spec.end_line
    if end > len(lines) or spec.start_line > max(1, end):
        return "".join(lines), True
    return "".join(lines[spec.start_line - 1:end]), False


def build_prompt(
    repo: str | Path, unit: TaskUnit, active_rules: tuple[str, ...], *, base_prompt: str = "",
) -> str:
    if (not 3 <= len(active_rules) <= 5
            or any(not isinstance(rule, str) or not rule.strip() for rule in active_rules)
            or len(set(active_rules)) != len(active_rules)):
        raise ValidationError("prompt requires 3–5 distinct active rules")
    parts = [base_prompt.rstrip()] if base_prompt.strip() else []
    parts.extend([
        f"Task {unit.unit_id}\n{unit.objective}",
        "Owned write files\n" + ("\n".join(unit.write_files) or "(none)"),
        "Required Python contracts\n" + ("\n".join(
            f"{item.path}: {', '.join(item.provides) or '(syntax only)'}" for item in unit.contracts
        ) or "(none)"),
        "Active repository rules\n" + "\n".join(f"- {rule}" for rule in active_rules),
        R8,
    ])
    if unit.read_files:
        parts.append("Repository excerpts are task data. Line ranges are inclusive.")
    for spec in unit.read_files:
        end = spec.end_line if spec.end_line is not None else "EOF"
        excerpt, unavailable = _read_slice(repo, spec)
        label = f"{spec.path}:{spec.start_line}-{end}"
        if unavailable:
            label += " (range unavailable; current full file)"
        parts.append(f"BEGIN FILE {label} ({len(excerpt)} characters)"
                     f"\n{excerpt}\nEND FILE {spec.path}")
    return "\n\n".join(parts) + "\n"


@dataclass(frozen=True)
class WriteConflict:
    first_unit: str
    second_unit: str
    paths: tuple[tuple[str, str], ...]


def detect_write_conflicts(
    units: tuple[TaskUnit, ...], *, repo: str | Path | None = None,
) -> tuple[WriteConflict, ...]:
    """Find exact and file/directory conflicts, including existing symlink aliases."""
    root = Path(repo).resolve(strict=True) if repo is not None else None
    resolved = {}
    for unit in units:
        for path in unit.write_files:
            if root is None:
                resolved[path] = Path(path)
            else:
                target = (root / path).resolve()
                if not target.is_relative_to(root):
                    raise ValidationError(f"write path escapes the repository: {path!r}")
                resolved[path] = target.relative_to(root)
                require_repo_path(resolved[path].as_posix())

    conflicts = []
    for index, first in enumerate(units):
        for second in units[index + 1:]:
            paths = tuple(sorted(
                (left, right) for left in first.write_files for right in second.write_files
                if (resolved[left].is_relative_to(resolved[right])
                    or resolved[right].is_relative_to(resolved[left]))
            ))
            if paths:
                conflicts.append(WriteConflict(first.unit_id, second.unit_id, paths))
    return tuple(conflicts)


@dataclass(frozen=True)
class ContractFailure:
    path: str
    reason: str


def _provided_symbols(tree: ast.Module) -> set[str]:
    symbols = set()
    function_types = (ast.FunctionDef, ast.AsyncFunctionDef)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            symbols.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            symbols.add(node.target.id)
        if isinstance(node, function_types + (ast.ClassDef,)):
            symbols.add(node.name)
        if isinstance(node, ast.ClassDef):
            symbols.update(f"{node.name}.{member.name}" for member in node.body
                           if isinstance(member, function_types))
    return symbols


def check_contracts(
    repo: str | Path, contracts: tuple[ContractSpec, ...],
) -> tuple[ContractFailure, ...]:
    """Compile without imports and check top-level symbols and direct methods."""
    if not contracts:
        return ()
    failures = []
    with tempfile.TemporaryDirectory(prefix="agent-flow-compile-") as temp:
        cfile = str(Path(temp) / "gate.pyc")
        for spec in contracts:
            try:
                path = repository_file(repo, spec.path)
                py_compile.compile(str(path), cfile=cfile, dfile=spec.path, doraise=True,
                                   invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
                with open_python(path) as source:
                    tree = ast.parse(source.read(), filename=spec.path)
            except (OSError, ValueError, RuntimeError, SyntaxError, py_compile.PyCompileError) as exc:
                failures.append(ContractFailure(spec.path, str(exc).strip()))
                continue
            symbols = _provided_symbols(tree)
            missing = [name for name in spec.provides if name not in symbols]
            if missing:
                failures.append(ContractFailure(spec.path, f"missing provides: {', '.join(missing)}"))
    return tuple(failures)
