import os
import tempfile
import unittest
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from agent_flow.harness import (
    HEAVY_HIGH_KIB, MEMORY_KIB, R8, build_codex_home, build_prompt, check_admission,
    check_contracts, detect_write_conflicts, mem_available_kib, worker_environment,
)
from agent_flow.schema import ContractSpec, FileSlice, TaskUnit, ValidationError
from test_schema import RULES, manifest


class HarnessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()

    def test_clean_worker_home_and_explicit_environment(self):
        with patch.dict(os.environ, {"CODEX_HOME": "/inherited", "SECRET": "present"}):
            first = build_codex_home(self.root)
            second = build_codex_home(self.root)
            env = worker_environment(first)
        self.assertNotEqual(first, second)
        self.assertEqual(list(first.iterdir()), [])
        self.assertEqual(first.stat().st_mode & 0o777, 0o700)
        self.assertEqual(env["CODEX_HOME"], str(first))
        self.assertEqual(env["HOME"], str(first))
        self.assertNotIn("SECRET", env)

    def test_live_admission_and_reservations(self):
        fixture = self.root / "meminfo"
        fixture.write_text(f"MemFree: 1 kB\nMemAvailable: {MEMORY_KIB['light']} kB\n")
        self.assertTrue(check_admission("light", meminfo=fixture).admitted)
        self.assertFalse(check_admission("light", meminfo=fixture, reserved_kib=1).admitted)
        self.assertFalse(check_admission("heavy", meminfo=fixture).admitted)
        fixture.write_text(f"MemAvailable: {HEAVY_HIGH_KIB} kB\n")
        self.assertTrue(check_admission("heavy", meminfo=fixture, heavy_kib=HEAVY_HIGH_KIB).admitted)
        fixture.write_text("MemAvailable: 500 MB\n")
        with self.assertRaises(ValidationError):
            mem_available_kib(fixture)

    def test_deterministic_prompt_with_exact_slice(self):
        (self.repo / "input.txt").write_bytes(b"before\r\nline two\r\nline three\r\nafter")
        unit = manifest().units[0]
        prompt = build_prompt(self.repo, unit, RULES, base_prompt="Base instruction")
        self.assertEqual(build_prompt(self.repo, unit, RULES, base_prompt="Base instruction"), prompt)
        self.assertIn("line two\r\nline three\r\n", prompt)
        self.assertNotIn("before\r", prompt)
        self.assertNotIn("\nafter", prompt)
        for item in (*RULES, R8, "Service.run", "service.py"):
            self.assertIn(item, prompt)
        self.assertIn("leave any independent passing work in the working tree (the harness captures and commits it; do not run git commit)", R8)
        with self.assertRaises(ValidationError):
            build_prompt(self.repo, unit, RULES[:2])

    def test_shortened_file_uses_full_contents_for_unavailable_range(self):
        path = self.repo / "input.txt"
        path.write_text("one\ntwo\nthree\nfour\n")
        unit = TaskUnit("a", "x", (), (FileSlice("input.txt", 2, 3),))
        prompt = build_prompt(self.repo, unit, RULES)
        self.assertIn("BEGIN FILE input.txt:2-3 (10 characters)\ntwo\nthree\n\nEND FILE", prompt)
        path.write_text("one\ntwo\n")
        prompt = build_prompt(self.repo, unit, RULES)
        self.assertIn("BEGIN FILE input.txt:2-3 (range unavailable; current full file)"
                      " (8 characters)\none\ntwo\n\nEND FILE", prompt)
        unit = TaskUnit("a", "x", (), (FileSlice("input.txt", 9),))
        self.assertIn("input.txt:9-EOF (range unavailable; current full file)",
                      build_prompt(self.repo, unit, RULES))

    def test_reject_path_escape(self):
        outside = self.root / "outside.py"
        outside.write_text("def hidden(): pass\n")
        (self.repo / "alias.py").symlink_to(outside)
        with self.assertRaisesRegex(ValidationError, "escapes"):
            build_prompt(self.repo, TaskUnit("a", "x", (), (FileSlice("alias.py"),)), RULES)
        with self.assertRaisesRegex(ValidationError, "escapes"):
            detect_write_conflicts((TaskUnit("a", "x", ("alias.py",)),), repo=self.repo)
        self.assertIn("escapes", check_contracts(self.repo, (ContractSpec("alias.py"),))[0].reason)

    def test_conflicts_cover_exact_and_parent_paths(self):
        a = TaskUnit("a", "x", ("src", "shared.py"))
        b = TaskUnit("b", "x", ("shared.py", "src/example.py"))
        c = TaskUnit("c", "x", ("src_alt/example.py",))
        conflict, = detect_write_conflicts((a, b, c))
        self.assertEqual((conflict.first_unit, conflict.second_unit), ("a", "b"))
        self.assertEqual(conflict.paths, (("shared.py", "shared.py"), ("src", "src/example.py")))
        (self.repo / "alias").symlink_to("src")
        alias = TaskUnit("d", "x", ("alias/example.py",))
        self.assertEqual(len(detect_write_conflicts((b, alias), repo=self.repo)), 1)

    def test_gate_checks_definitions_without_imports_or_repo_artifacts(self):
        (self.repo / "ok.py").write_text(
            "raise RuntimeError('must never import')\n"
            "first = second = 1\n"
            "annotated: int = 2\n"
            "unpacked, other = (1, 2)\n"
            "if True:\n    conditional = 1\n"
            "class Service:\n    async def run(self): pass\n"
            "def entry():\n    def nested(): pass\n"
        )
        contracts = (ContractSpec("ok.py", ("Service", "Service.run", "entry", "first", "second", "annotated")),)
        self.assertEqual(check_contracts(self.repo, contracts), ())
        self.assertEqual(sorted(path.name for path in self.repo.iterdir()), ["ok.py"])
        (self.repo / "syntax.py").write_text("return 1\n")
        failures = check_contracts(self.repo, (
            ContractSpec("ok.py", ("nested", "Service.missing", "unpacked", "conditional")),
            ContractSpec("syntax.py"), ContractSpec("missing.py"),
        ))
        self.assertIn("missing provides: nested, Service.missing, unpacked, conditional", failures[0].reason)
        self.assertIn("outside function", failures[1].reason)
        self.assertEqual(failures[2].path, "missing.py")

    def test_representative_static_gate_under_100ms(self):
        contracts = tuple(ContractSpec(f"sample{i}.py", ("entry",)) for i in range(12))
        for spec in contracts:
            (self.repo / spec.path).write_text("def entry():\n    return 1\n")
        start = perf_counter()
        self.assertEqual(check_contracts(self.repo, contracts), ())
        self.assertLess(perf_counter() - start, 0.1)
