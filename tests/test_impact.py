import tempfile
import unittest
from pathlib import Path

from agent_flow.impact import trace_impact
from agent_flow.schema import ValidationError


class ImpactTests(unittest.TestCase):
    def test_relative_imports_transitive_dependents_cycles_and_tests(self):
        files = {
            "src/pkg/__init__.py": "",
            "src/pkg/a.py": "from .b import value\n",
            "src/pkg/b.py": "from . import a\nvalue = 1\n",
            "src/pkg/sub/__init__.py": "from .. import a\n",
            "src/pkg/sub/service.py": "from ..a import value\n",
            "tests/test_service.py": "from pkg.sub import service\n",
            "test_b.py": "assert True\n",
            "unrelated.py": "import math\n",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, source in files.items():
                path = root / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_text(source)
            result = trace_impact(root, ["src/pkg/b.py", "src/pkg/b.py"])
        self.assertEqual(result.changed, ("src/pkg/b.py",))
        self.assertEqual(result.dependents, (
            "src/pkg/a.py", "src/pkg/sub/__init__.py", "src/pkg/sub/service.py", "tests/test_service.py",
        ))
        self.assertEqual(result.tests, ("test_b.py", "tests/test_service.py"))
        self.assertEqual(result.unresolved, ())

    def test_deleted_module_and_dynamic_import_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "consumer.py").write_text(
                "from importlib import import_module as load\nload('removed')\nload(name)\n"
                "__import__(other)\n"
            )
            (root / "broken.py").write_text("def :")
            result = trace_impact(root, ["removed.py"])
            with self.assertRaises(ValidationError):
                trace_impact(root, ["../escape.py"])
        self.assertEqual(result.dependents, ("consumer.py",))
        self.assertEqual([(edge.path, edge.line) for edge in result.unresolved],
                         [("broken.py", 1), ("consumer.py", 3), ("consumer.py", 4)])
