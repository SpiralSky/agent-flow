import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

from agent_flow.backlog import BacklogGoal, load_backlog, main, run_backlog
from agent_flow.schema import ValidationError


class BacklogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'backlog.json'
        self.data = [{'run_id': x, 'goal': 'goal', 'acceptance': ['one', 'two'],
                      'verify_cmd': 'true'} for x in ('a', 'b', 'c')]
        self.goals = tuple(BacklogGoal(x, 'goal', ('one',), 'true') for x in ('a', 'b', 'c'))

    def test_load_and_invalid(self):
        self.path.write_text(json.dumps(self.data))
        self.assertEqual(len(load_backlog(self.path)), 3)
        for data in ([self.data[0], self.data[0]], [{'run_id': 'a', 'goal': 'g', 'verify_cmd': 'true'}],
                     [{'run_id': '../bad', 'goal': 'g', 'acceptance': ['a'], 'verify_cmd': 'true'}]):
            self.path.write_text(json.dumps(data))
            with self.assertRaises(ValidationError):
                load_backlog(self.path)

    def test_sequential_and_apply(self):
        calls = []
        def execute(item, repo, run):
            calls.append(('execute', item.run_id))
            return {'status': 'failed' if item.run_id == 'b' else 'passed'}
        def apply(run, repo):
            calls.append(('apply', run.name))
        result = run_backlog(self.root, self.root, self.goals, auto_apply=True,
                             stop_on_failure=False, execute_goal=execute, apply_goal=apply)
        self.assertEqual(calls, [('execute', 'a'), ('apply', 'a'), ('execute', 'b'),
                                 ('execute', 'c'), ('apply', 'c')])
        self.assertEqual((result['status'], result['passed'], result['failed']), ('stopped', 2, 1))

    def test_stop_resume_and_apply_failure(self):
        (self.root / 'a').mkdir()
        (self.root / 'a' / 'state.json').write_text('{"status":"passed"}')
        calls = []
        def execute(item, repo, run):
            calls.append(item.run_id)
            return 'passed'
        def apply(run, repo):
            raise RuntimeError('apply broke')
        result = run_backlog(self.root, self.root, self.goals, auto_apply=True,
                             execute_goal=execute, apply_goal=apply)
        self.assertEqual([r['status'] for r in result['results']],
                         ['skipped_passed', 'failed', 'not_run'])
        self.assertEqual(calls, ['b'])
        self.assertEqual(result['results'][1]['error'], 'apply broke')
        self.assertEqual((result['skipped'], result['failed']), (1, 1))

    def test_default_adapters(self):
        goal = BacklogGoal('a', 'goal', ('first', 'second'), 'verify', 'm', 'high', 'p', 'low', 'cheap')
        with patch('agent_flow.backlog.subprocess.run', side_effect=[
                subprocess.CompletedProcess([], 0, '{"status":"passed"}', ''),
                subprocess.CompletedProcess([], 0, '{"applied":true}', '')]) as run:
            result = run_backlog(self.root, self.root / 'work', (goal,), auto_apply=True,
                                 records_db=Path('db'), auth_source=Path('auth'), codex_bin=Path('codex'))
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(run.call_args_list[0].args[0], [sys.executable, '-m', 'agent_flow', 'run',
            '--repo', str(self.root), '--run-dir', str(self.root / 'work/a'), '--run-id', 'a',
            '--goal', 'goal', '--acceptance', 'first', '--acceptance', 'second', '--verify-cmd', 'verify',
            '--records-db', 'db', '--auth-source', 'auth', '--codex-bin', 'codex', '--model', 'm',
            '--effort', 'high', '--planner-model', 'p', '--planner-effort', 'low', '--tradeoff', 'cheap'])
        self.assertEqual(run.call_args_list[1].args[0], [sys.executable, '-m', 'agent_flow', 'apply',
                                                       str(self.root / 'work/a'), '--repo', str(self.root)])
        self.assertTrue(run.call_args_list[0].kwargs['capture_output'])

    def test_main_exit_codes(self):
        args = ['--repo', str(self.root), '--work-dir', str(self.root), '--backlog', str(self.path)]
        self.path.write_text(json.dumps(self.data[:1]))
        for child_code, expected in ((0, 0), (1, 1)):
            stdout = io.StringIO()
            with patch('agent_flow.backlog.subprocess.run', return_value=subprocess.CompletedProcess(
                    [], child_code, '{"status":"passed"}', 'failed')), redirect_stdout(stdout):
                self.assertEqual(main(args), expected)
            output = json.loads(stdout.getvalue())
            self.assertEqual(stdout.getvalue(), json.dumps(output, sort_keys=True, separators=(',', ':')) + '\n')
        self.path.write_text('{}')
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 2)


if __name__ == '__main__':
    unittest.main()
