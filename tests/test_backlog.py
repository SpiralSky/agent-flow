import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

from agent_flow.approvals import Approvals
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

    def test_env_validation_and_loading(self):
        env = {'EMPTY': '', 'SPACE': '  ', 'EQUAL': 'a=b'}
        self.assertEqual(BacklogGoal('a', 'goal', ('one',), 'true', env=env).env, env)
        self.data[0]['env'] = env
        self.path.write_text(json.dumps(self.data[:1]))
        self.assertEqual(load_backlog(self.path)[0].env, env)
        for invalid in ({'': 'x'}, {'KEY': 1}, {1: 'x'}, [], 'bad'):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValidationError):
                    BacklogGoal('a', 'goal', ('one',), 'true', env=invalid)
                # JSON object keys are always strings, so use other invalid shapes on the wire.
                if invalid != {1: 'x'}:
                    self.data[0]['env'] = invalid
                    self.path.write_text(json.dumps(self.data[:1]))
                    with self.assertRaises(ValidationError):
                        load_backlog(self.path)

    def test_notifications_for_success_and_failure(self):
        for failing, continue_after, expected in ((None, False, ['a', 'b', 'c']),
                                                   ('b', False, ['a', 'b']),
                                                   ('b', True, ['a', 'b', 'c'])):
            with self.subTest(failing=failing, continue_after=continue_after):
                work = self.root / f'work-{failing}-{continue_after}'
                queue = work / 'queue.md'
                calls = []
                def execute(item, repo, run):
                    calls.append(item.run_id)
                    run.mkdir(parents=True)
                    Approvals(run / 'approvals.sqlite').request(
                        item.run_id, scope='local', reason='consent', rule='R8', actor='worker')
                    if item.run_id == failing:
                        raise RuntimeError('child failed')
                    return 'passed'
                result = run_backlog(self.root, work, self.goals, notify_queue=queue,
                                     stop_on_failure=not continue_after, execute_goal=execute)
                self.assertEqual(calls, expected)
                self.assertEqual(result['failed'], int(failing is not None))
                content = queue.read_text()
                for run_id in expected:
                    self.assertIn(f'approval_id: "{run_id}"', content)
                if failing and not continue_after:
                    self.assertEqual(result['results'][2]['status'], 'not_run')
        with patch('agent_flow.backlog.export_pending_approvals') as export:
            run_backlog(self.root, self.root, self.goals[:1], execute_goal=lambda *args: 'passed')
            export.assert_not_called()

    def test_main_notify_queue_flag(self):
        self.path.write_text(json.dumps(self.data[:1]))
        queue = self.root / 'queue.md'
        with patch('agent_flow.backlog.run_backlog', return_value={'status': 'passed'}) as run, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(main(['--repo', str(self.root), '--work-dir', str(self.root),
                                   '--backlog', str(self.path), '--notify-queue', str(queue),
                                   '--notify-cmd', 'adapter --send', '--resume']), 0)
        self.assertEqual(run.call_args.kwargs['notify_queue'], queue)
        self.assertEqual(run.call_args.kwargs['notify_cmd'], 'adapter --send')
        self.assertTrue(run.call_args.kwargs['resume'])

    def test_adapter_delivery_deduplication_and_failures(self):
        work = self.root / 'work'
        queue = self.root / 'selected.md'
        calls = []
        def execute(item, repo, run):
            calls.append(item.run_id)
            run.mkdir(parents=True, exist_ok=True)
            approvals = Approvals(run / 'approvals.sqlite')
            if not approvals.summarize_pending():
                approvals.request(item.run_id, scope='local', reason='consent', rule='R8', actor='worker')
            return 'passed'
        adapter = 'adapter --send'
        with patch('agent_flow.notify.subprocess.run', side_effect=[
                subprocess.CompletedProcess([], 7, '', ''),
                subprocess.TimeoutExpired('adapter', 10),
                subprocess.CompletedProcess([], 0, '', '')]) as command:
            result = run_backlog(self.root, work, self.goals, notify_queue=queue,
                                 notify_cmd=adapter, auto_apply=True, execute_goal=execute,
                                 apply_goal=lambda *args: True)
        self.assertEqual(calls, ['a', 'b', 'c'])
        self.assertEqual(result['status'], 'passed')
        self.assertTrue(all(r['applied'] for r in result['results']))
        self.assertEqual([r['notification']['status'] for r in result['results']],
                         ['nonzero_exit', 'timeout', 'success'])
        for call, goal in zip(command.call_args_list, self.goals):
            self.assertEqual([a['approval_id'] for a in json.loads(call.kwargs['input'])['approvals']],
                             [goal.run_id])
            self.assertEqual(call.kwargs['timeout'], 10)
        self.assertEqual(json.loads((work / 'backlog_state.json').read_text())['results'], result['results'])
        self.assertEqual(queue.read_text().count('- approval_id:'), 3)
        with patch('agent_flow.notify.subprocess.run') as command:
            again = run_backlog(self.root, work, self.goals, notify_queue=queue,
                                notify_cmd=adapter, execute_goal=execute)
        command.assert_not_called()
        self.assertEqual([r['notification']['status'] for r in again['results']], ['skipped'] * 3)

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

    def test_resume_retries_and_preserves_results_and_artifacts(self):
        work = self.root / 'work'
        calls = []
        def first(item, repo, run):
            calls.append(item.run_id)
            run.mkdir(parents=True)
            (run / 'state.json').write_text(json.dumps({'status': 'failed' if item.run_id == 'b' else 'passed'}))
            (run / 'artifact').write_text('original')
            return 'failed' if item.run_id == 'b' else 'passed'
        initial = run_backlog(self.root, work, self.goals, auto_apply=True, execute_goal=first,
                              apply_goal=lambda *args: True)
        self.assertEqual(calls, ['a', 'b'])
        self.assertEqual([r['status'] for r in initial['results']], ['passed', 'failed', 'not_run'])
        # A completed run can be applied even if the backlog snapshot is stale.
        (work / 'c').mkdir()
        (work / 'c' / 'state.json').write_text('{"status":"passed"}')
        calls.clear()
        def retry(item, repo, run):
            calls.append(('execute', item.run_id))
            self.assertFalse(run.exists())
            run.mkdir()
            return 'passed'
        def apply(run, repo):
            calls.append(('apply', run.name))
            return True
        result = run_backlog(self.root, work, self.goals, resume=True, auto_apply=True,
                             execute_goal=retry, apply_goal=apply)
        self.assertEqual(calls, [('execute', 'b'), ('apply', 'b'), ('apply', 'c')])
        self.assertEqual(result['results'][0], initial['results'][0])
        self.assertTrue(all(r['applied'] for r in result['results']))
        self.assertEqual(next(work.glob('.b-attempt-*/b/artifact')).read_text(), 'original')
        self.assertFalse(list(work.glob('.c-attempt-*')))
        self.assertEqual(json.loads((work / 'c' / 'state.json').read_text())['status'], 'passed')
        self.assertEqual(json.loads((work / 'backlog_state.json').read_text())['results'], result['results'])

    def test_resume_applies_passed_run_with_running_snapshot(self):
        work = self.root / 'work'
        run = work / 'a'
        run.mkdir(parents=True)
        (run / 'state.json').write_text('{"status":"passed"}')
        (run / 'artifact').write_text('original')
        (work / 'backlog_state.json').write_text(json.dumps({
            'status': 'running', 'current_run_id': 'a',
            'results': [{'run_id': 'a', 'status': 'running', 'applied': False, 'error': None}],
        }))
        calls = []
        result = run_backlog(self.root, work, self.goals[:1], resume=True, auto_apply=True,
                             execute_goal=lambda *args: self.fail('saved run executed'),
                             apply_goal=lambda run_dir, repo: calls.append(run_dir))
        self.assertEqual(calls, [run])
        self.assertEqual((run / 'artifact').read_text(), 'original')
        self.assertFalse(list(work.glob('.a-attempt-*')))
        self.assertEqual(result['results'][0]['status'], 'passed')
        self.assertTrue(result['results'][0]['applied'])
        self.assertEqual(json.loads((work / 'backlog_state.json').read_text())['results'], result['results'])

    def test_resume_applies_saved_pass_and_matches_current_order(self):
        work = self.root / 'work'
        def execute(item, repo, run):
            run.mkdir(parents=True)
            (run / 'state.json').write_text('{"status":"passed"}')
            return 'passed'
        initial = run_backlog(self.root, work, self.goals[:2], execute_goal=execute)
        calls = []
        result = run_backlog(self.root, work, self.goals[1::-1], resume=True, auto_apply=True,
                             execute_goal=lambda *args: self.fail('saved run executed'),
                             apply_goal=lambda run, repo: calls.append(run.name))
        self.assertEqual(calls, ['b', 'a'])
        self.assertEqual([r['run_id'] for r in result['results']], ['b', 'a'])
        self.assertTrue(all(r['applied'] for r in result['results']))
        self.assertFalse(any(r['applied'] for r in initial['results']))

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

    def test_progress_snapshots(self):
        for continue_after in (False, True):
            with self.subTest(continue_after=continue_after):
                work = self.root / str(continue_after) / 'work'
                (work / 'a').mkdir(parents=True)
                (work / 'a' / 'state.json').write_text('{"status":"passed"}')
                snapshots, temp_names = [], []
                def replace_snapshot(source, destination):
                    source, destination = Path(source), Path(destination)
                    self.assertEqual(source.parent, work)
                    self.assertEqual(destination, work / 'backlog_state.json')
                    temp_names.append(source.name)
                    snapshots.append(json.loads(source.read_text()))
                    os_replace(source, destination)
                def execute(item, repo, run):
                    current = json.loads((work / 'backlog_state.json').read_text())
                    self.assertEqual(current['status'], 'running')
                    self.assertEqual(current['current_run_id'], item.run_id)
                    return 'passed'
                def apply(run, repo):
                    if run.name == 'b':
                        return False
                    return True
                os_replace = os.replace
                with patch('agent_flow.backlog.os.replace', side_effect=replace_snapshot):
                    result = run_backlog(self.root, work, self.goals, auto_apply=True,
                                         stop_on_failure=not continue_after,
                                         execute_goal=execute, apply_goal=apply)
                self.assertEqual(len(temp_names), len(set(temp_names)))
                self.assertEqual(list(work.glob('.backlog-state-*.tmp')), [])
                self.assertEqual([s['current_run_id'] for s in snapshots],
                                 [x for run_id in ('a', 'b', *(['c'] if continue_after else []))
                                  for x in (run_id, None)] + [None])
                self.assertTrue(all(s['schema_version'] == 1 and s['status'] == 'running'
                                    for s in snapshots[:-1]))
                self.assertEqual(snapshots[1]['results'][0]['status'], 'skipped_passed')
                self.assertEqual(snapshots[3]['results'][1]['status'], 'failed')
                self.assertEqual(snapshots[3]['failed'], 1)
                self.assertEqual(snapshots[-1], {**result, 'schema_version': 1, 'current_run_id': None})
                self.assertEqual(json.loads((work / 'backlog_state.json').read_text()), snapshots[-1])
                self.assertEqual(result['results'][2]['status'], 'passed' if continue_after else 'not_run')

    def test_empty_snapshot_and_replace_failure_cleanup(self):
        work = self.root / 'nested' / 'work'
        result = run_backlog(self.root, work, ())
        self.assertEqual(json.loads((work / 'backlog_state.json').read_text()),
                         {**result, 'schema_version': 1, 'current_run_id': None})
        original = (work / 'backlog_state.json').read_text()
        with patch('agent_flow.backlog.os.replace', side_effect=OSError('replace failed')):
            with self.assertRaisesRegex(OSError, 'replace failed'):
                run_backlog(self.root, work, self.goals[:1])
        self.assertEqual((work / 'backlog_state.json').read_text(), original)
        self.assertEqual(list(work.glob('.backlog-state-*.tmp')), [])

    def test_default_adapters(self):
        goal = BacklogGoal('a', 'goal', ('first', 'second'), 'verify', 'm', 'high', 'p', 'low', 'cheap', {'EMPTY': '', 'SPACE': '  ', 'EQUAL': 'a=b'})
        with patch('agent_flow.backlog.subprocess.run', side_effect=[
                subprocess.CompletedProcess([], 0, '{"status":"passed"}', ''),
                subprocess.CompletedProcess([], 0, '{"applied":true}', '')]) as run:
            result = run_backlog(self.root, self.root / 'work', (goal,), auto_apply=True,
                                 records_db=Path('db'), auth_source=Path('auth'), codex_bin=Path('codex'))
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(run.call_args_list[0].args[0], [sys.executable, '-m', 'agent_flow', 'run',
            '--repo', str(self.root), '--run-dir', str(self.root / 'work/a'), '--run-id', 'a',
            '--goal', 'goal', '--acceptance', 'first', '--acceptance', 'second', '--verify-cmd', 'verify',
            '--env', 'EMPTY=', '--env', 'SPACE=  ', '--env', 'EQUAL=a=b',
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
