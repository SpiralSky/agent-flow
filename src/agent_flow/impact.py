"""Static local Python dependency tracing without importing project code."""

from __future__ import annotations

import ast
import os
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from tokenize import open as open_python

from .schema import ValidationError, require_repo_path


@dataclass(frozen=True, order=True)
class UnresolvedEdge:
    path: str
    line: int
    reason: str


@dataclass(frozen=True)
class Impact:
    changed: tuple[str, ...]
    dependents: tuple[str, ...]
    tests: tuple[str, ...]
    unresolved: tuple[UnresolvedEdge, ...]


def _is_test(path: str) -> bool:
    file = Path(path)
    return (file.stem.startswith("test_") or file.stem.endswith("_test")
            or file.name == "conftest.py"
            or "tests" in file.parts[:-1] or "test" in file.parts[:-1])


def trace_impact(repo: str | Path, changed_paths, *, source_roots=(".", "src")) -> Impact:
    """Return reverse-import closure and import- or filename-associated tests.

    Source roots are relative to the repository. Unresolved edges anywhere in
    the tree are reported because a dynamic importer may depend on any change.
    """
    root = Path(repo).resolve(strict=True)
    changed = tuple(sorted(set(changed_paths)))
    for path in changed:
        require_repo_path(path)
    source_roots = tuple(source_roots)
    for path in source_roots:
        if path != ".":
            require_repo_path(path)
    paths = set()
    for directory, folders, files in os.walk(root):
        folders[:] = [name for name in folders
                      if not name.startswith(".") and name != "__pycache__"]
        for name in files:
            path = Path(directory) / name
            if path.suffix == ".py" and not path.is_symlink() and not name.startswith("."):
                paths.add(path.relative_to(root).as_posix())

    modules = defaultdict(set)
    names = defaultdict(set)
    for path in sorted(paths | {p for p in changed if p.endswith(".py")}):
        for source in source_roots:
            relative = Path(path)
            if not relative.is_relative_to(source):
                continue
            parts = relative.relative_to(source).with_suffix("").parts
            parts = parts[:-1] if parts[-1] == "__init__" else parts
            if parts and all(part.isidentifier() for part in parts):
                name = ".".join(parts)
                modules[name].add(path)
                names[path].add(name)

    reverse = defaultdict(set)
    unresolved = set()

    def reference(path, module):
        parts = module.split(".")
        for size in range(1, len(parts) + 1):
            for target in modules.get(".".join(parts[:size]), ()):
                reverse[target].add(path)

    for path in sorted(paths):
        try:
            with open_python(root / path) as stream:
                tree = ast.parse(stream.read(), filename=path)
        except (OSError, SyntaxError, UnicodeError) as exc:
            unresolved.add(UnresolvedEdge(path, getattr(exc, "lineno", None) or 0,
                                          "unreadable Python source"))
            continue
        module_aliases = {"importlib", "builtins", "runpy"}
        import_module_aliases = {"__import__"}
        path_loader_aliases = set()
        importer_methods = {"import_module", "__import__", "run_module", "run_path",
                            "exec_module", "load_module", "spec_from_file_location"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    reference(path, alias.name)
                    if alias.name in {"importlib", "builtins", "runpy"} or alias.name.startswith("importlib."):
                        module_aliases.add(alias.asname or alias.name.partition(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module in {
                "importlib", "importlib.util", "importlib.machinery", "builtins", "runpy",
            }:
                for alias in node.names:
                    if alias.name in {"import_module", "__import__", "run_module"}:
                        import_module_aliases.add(alias.asname or alias.name)
                    elif alias.name in importer_methods:
                        path_loader_aliases.add(alias.asname or alias.name)
                if node.module == "importlib":
                    module_aliases.update(alias.asname or alias.name for alias in node.names
                                          if alias.name in {"util", "machinery"})
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                bases = {node.module or ""}
                if node.level:
                    bases = set()
                    for name in names[path]:
                        package = name.split(".")
                        if Path(path).name != "__init__.py":
                            package.pop()
                        if len(package) >= node.level:
                            prefix = package[:len(package) - node.level + 1]
                            bases.add(".".join(prefix + ([node.module] if node.module else [])))
                    if not bases:
                        unresolved.add(UnresolvedEdge(path, node.lineno, "invalid relative import"))
                for base in bases:
                    reference(path, base)
                    for alias in node.names:
                        reference(path, ".".join(filter(None, (base, alias.name))))
            elif isinstance(node, ast.Call):
                fn = node.func
                direct = isinstance(fn, ast.Name) and fn.id in import_module_aliases
                owner = fn.value if isinstance(fn, ast.Attribute) else None
                while isinstance(owner, ast.Attribute):
                    owner = owner.value
                attribute = (isinstance(fn, ast.Attribute) and fn.attr in importer_methods
                             and (fn.attr in {"exec_module", "load_module", "spec_from_file_location"}
                                  or isinstance(owner, ast.Name) and owner.id in module_aliases))
                path_loader = isinstance(fn, ast.Name) and fn.id in path_loader_aliases
                if not (direct or attribute or path_loader):
                    continue
                value = node.args[0] if node.args else None
                if (isinstance(value, ast.Constant) and isinstance(value.value, str)
                        and value.value and not value.value.startswith(".")
                        and (direct or attribute and fn.attr in {"import_module", "__import__", "run_module"})
                        and len(node.args) == 1 and not node.keywords):
                    reference(path, value.value)
                else:
                    unresolved.add(UnresolvedEdge(path, node.lineno, "dynamic import"))

    affected = set(changed)
    pending = list(changed)
    while pending:
        for dependent in reverse[pending.pop()] - affected:
            affected.add(dependent)
            pending.append(dependent)

    stems = {Path(path).stem for path in affected if path.endswith(".py") and not _is_test(path)}
    tests = {path for path in affected if _is_test(path)}
    tests.update(path for path in paths if _is_test(path) and (
        Path(path).stem.removeprefix("test_").removesuffix("_test") in stems
        or Path(path).stem in stems))
    return Impact(changed, tuple(sorted(affected - set(changed))), tuple(sorted(tests)),
                  tuple(sorted(unresolved)))
