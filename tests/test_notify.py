import concurrent.futures
import shlex
import tempfile
import unittest
from pathlib import Path

from agent_flow.approvals import Approvals
from agent_flow.notify import export_pending_approvals, format_approval_entry


class NotifyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run = self.root / "run with spaces"
        self.run.mkdir()
        self.queue = self.root / "nested" / "queue.md"

    def request(self, request_id):
        Approvals(self.run / "approvals.sqlite").request(
            request_id, scope="local", reason="needs consent", rule="R8", actor="worker")

    def test_format_and_shell_quoting(self):
        entry = format_approval_entry({"approval_id": "a'b; $(touch nope)",
                                       "kind": "local", "prompt": "ask\nnow",
                                       "default_choice": None}, self.run)
        self.assertEqual(len(entry.splitlines()), 1)
        self.assertIn('default_choice: none', entry)
        self.assertIn('prompt: "ask\\nnow"', entry)
        for decision in ("allow", "deny"):
            command = entry.split(f"{decision}: `", 1)[1].split("`", 1)[0]
            self.assertEqual(shlex.split(command), ["agent-flow", "approve", str(self.run),
                                                   "a'b; $(touch nope)", f"--{decision}",
                                                   "--actor", "user"])

    def test_fresh_persisted_and_idempotent(self):
        self.request("one")
        self.request("two")
        expected = {"pending_count": 2, "exported_count": 2, "skipped_count": 0,
                    "queue_file": str(self.queue)}
        self.assertEqual(export_pending_approvals(self.run, self.queue), expected)
        original = self.queue.read_text()
        self.assertTrue(original.startswith("# Pending Agent-Flow Approvals\n"))
        self.assertIn('approval_id: "one"; kind: "local"; prompt: "needs consent"; default_choice: none', original)
        self.assertEqual(export_pending_approvals(self.run, self.queue),
                         {**expected, "exported_count": 0, "skipped_count": 2})
        self.assertEqual(self.queue.read_text(), original)

    def test_exact_id_and_existing_content(self):
        self.request("abc")
        self.request("abcd")
        self.queue.parent.mkdir()
        existing = 'Notes mentioning abc\n- approval_id: "abcd"; existing entry\n'
        self.queue.write_text(existing)
        result = export_pending_approvals(self.run, self.queue)
        self.assertEqual((result["exported_count"], result["skipped_count"]), (1, 1))
        self.assertTrue(self.queue.read_text().startswith(existing))
        self.assertIn('approval_id: "abc";', self.queue.read_text())

    def test_missing_database(self):
        self.assertEqual(export_pending_approvals(self.run, self.queue),
                         {"pending_count": 0, "exported_count": 0, "skipped_count": 0,
                          "queue_file": str(self.queue)})
        self.assertEqual(self.queue.read_text(), "# Pending Agent-Flow Approvals\n")
        self.assertFalse((self.run / "approvals.sqlite").exists())

    def test_competing_exports(self):
        self.request("only")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: export_pending_approvals(self.run, self.queue), range(8)))
        self.assertEqual(sum(result["exported_count"] for result in results), 1)
        self.assertEqual(self.queue.read_text().count('approval_id: "only";'), 1)


if __name__ == "__main__":
    unittest.main()
