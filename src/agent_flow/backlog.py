"""Execute a sequence of goal runs, optionally applying each successful run."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import subprocess
import sys
from dataclasses import dataclass, replace
from typing import get_type_hints
from pathlib import Path

from .notify import export_pending_approvals
from .schema import JsonModel, ValidationError, _decode, _identifier, load_json


@dataclass(frozen=True)
class BacklogGoal(JsonModel):
    run_id: str
    goal: str
    acceptance: tuple[str, ...]
    verify_cmd: str
    model: str | None = None
    effort: str | None = None
    planner_model: str = 'gpt-6.2-sol'
    planner_effort: str = 'low'
    tradeoff: str = 'balanced'
    env: dict[str, str] | None = None

    def __post_init__(self):
        for name, annotation in get_type_hints(type(self)).items():
            if name != 'env':
                _decode(getattr(self, name), annotation, f'{type(self).__name__}.{name}', wire=False)
        self.validate()

    @classmethod
    def from_dict(cls, data, *, location=''):
        if type(data) is not dict or 'env' not in data:
            return super().from_dict(data, location=location)
        fields = dict(data)
        env = fields.pop('env')
        return replace(super().from_dict(fields, location=location), env=env)

    def validate(self):
        if self.env is not None and (type(self.env) is not dict or any(
                type(key) is not str or not key or type(value) is not str
                for key, value in self.env.items())):
            raise ValidationError('env must map non-empty string keys to string values')
        _identifier(self.run_id)
        if not self.acceptance:
            raise ValidationError('acceptance must not be empty')
        if self.effort is not None and self.effort not in ('low', 'medium', 'high', 'xhigh'):
            raise ValidationError('invalid effort')
        if self.tradeoff not in ('fast', 'balanced', 'cheap'):
            raise ValidationError('invalid tradeoff')


def load_backlog(path: str | Path) -> tuple[BacklogGoal, ...]:
    try:
        data = load_json(Path(path).read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(str(exc)) from exc
    if type(data) is not list:
        raise ValidationError('backlog must be a list')
    goals = tuple(BacklogGoal.from_dict(item, location=f'backlog[{i}]')
                  for i, item in enumerate(data))
    if len({item.run_id for item in goals}) != len(goals):
        raise ValidationError('duplicate run_id')
    return goals


def _child(command):
    result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace')
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or
                           f'command exited with status {result.returncode}')
    return result.stdout


def run_backlog(repo: Path, work_dir: Path, goals: tuple[BacklogGoal, ...], *,
                auto_apply: bool = False, stop_on_failure: bool = True,
                resume: bool = False,
                records_db: Path | None = None, auth_source: Path | None = None,
                codex_bin: Path | None = None, notify_queue: Path | None = None,
                notify_cmd: str | None = None,
                execute_goal=None, apply_goal=None) -> dict:
    """Run goals and publish progress in ``work_dir/backlog_state.json``.

    The version 1 snapshot contains the return summary plus schema_version and
    current_run_id. Its status is running until the terminal summary is written;
    unprocessed goals have not_run results. Each snapshot replaces the previous
    file atomically using a unique temporary file in the same directory.
    """
    repo, work_dir = Path(repo), Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    def execute(item, repository, run_dir):
        command = [sys.executable, '-m', 'agent_flow', 'run', '--repo', str(repository),
                   '--run-dir', str(run_dir), '--run-id', item.run_id, '--goal', item.goal]
        for criterion in item.acceptance:
            command.extend(['--acceptance', criterion])
        command.extend(['--verify-cmd', item.verify_cmd])
        for key, value in (item.env or {}).items():
            command.extend(['--env', f'{key}={value}'])
        for flag, value in (('--records-db', records_db), ('--auth-source', auth_source),
                            ('--codex-bin', codex_bin), ('--model', item.model),
                            ('--effort', item.effort), ('--planner-model', item.planner_model),
                            ('--planner-effort', item.planner_effort), ('--tradeoff', item.tradeoff)):
            if value is not None:
                command.extend([flag, str(value)])
        return json.loads(_child(command))

    def apply(run_dir, repository):
        _child([sys.executable, '-m', 'agent_flow', 'apply', str(run_dir), '--repo', str(repository)])
        return True

    execute_goal = execute_goal or execute
    apply_goal = apply_goal or apply
    results = [{'run_id': item.run_id, 'status': 'not_run', 'applied': False, 'error': None}
               for item in goals]
    snapshot_path = work_dir / 'backlog_state.json'
    prior = {}
    if resume and snapshot_path.exists():
        snapshot = json.loads(snapshot_path.read_text(encoding='utf-8'))
        prior = {entry['run_id']: entry for entry in snapshot['results']}
        for index, item in enumerate(goals):
            entry = prior.get(item.run_id)
            if entry and entry.get('status') == 'passed' and (not auto_apply or entry.get('applied') is True):
                results[index] = dict(entry)

    def summary():
        failed = sum(r['status'] == 'failed' for r in results)
        return {'status': 'stopped' if failed else 'passed', 'total': len(goals),
                'passed': sum(r['status'] == 'passed' for r in results),
                'skipped': sum(r['status'] == 'skipped_passed' for r in results),
                'failed': failed, 'results': results}

    def publish(status, current_run_id):
        snapshot = {**summary(), 'schema_version': 1, 'status': status,
                    'current_run_id': current_run_id}
        fd, name = tempfile.mkstemp(dir=work_dir, prefix='.backlog-state-', suffix='.tmp')
        temp = Path(name)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(snapshot, stream, allow_nan=False)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, work_dir / 'backlog_state.json')
        finally:
            temp.unlink(missing_ok=True)

    stopped = False
    for item, result in zip(goals, results):
        if stopped:
            break
        if resume and result['status'] == 'passed':
            continue
        publish('running', item.run_id)
        run_dir = work_dir / item.run_id
        try:
            state_path = run_dir / 'state.json'
            state_passed = (state_path.exists() and
                            json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'passed')
            previous = prior.get(item.run_id, {})
            apply_saved = (resume and auto_apply and state_passed and
                           previous.get('status') in ('passed', 'failed'))
            if not resume and state_passed:
                result['status'] = 'skipped_passed'
            else:
                if not apply_saved:
                    if resume and run_dir.exists():
                        archive = Path(tempfile.mkdtemp(dir=work_dir, prefix=f'.{item.run_id}-attempt-'))
                        run_dir.rename(archive / item.run_id)
                    try:
                        outcome = execute_goal(item, repo, run_dir)
                    finally:
                        if notify_queue is not None:
                            if notify_cmd is None:
                                export_pending_approvals(run_dir, notify_queue)
                            else:
                                exported = export_pending_approvals(run_dir, notify_queue, notify_cmd=notify_cmd)
                                result['notification'] = exported['notification']
                    status = outcome.get('status') if isinstance(outcome, dict) else outcome
                    if status != 'passed':
                        raise RuntimeError(f'goal did not pass: {status}')
                if auto_apply:
                    applied = apply_goal(run_dir, repo)
                    if applied is False or (isinstance(applied, dict) and applied.get('applied') is False):
                        raise RuntimeError('apply failed')
                    result['applied'] = True
                result['status'] = 'passed'
        except Exception as exc:
            result['status'] = 'failed'
            result['error'] = str(exc) or type(exc).__name__
            stopped = stop_on_failure
        publish('running', None)
    result_summary = summary()
    publish(result_summary['status'], None)
    return result_summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--work-dir', required=True, type=Path)
    parser.add_argument('--backlog', required=True, type=Path)
    parser.add_argument('--auto-apply', action='store_true')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--continue-on-failure', action='store_true')
    parser.add_argument('--records-db', type=Path)
    parser.add_argument('--auth-source', type=Path)
    parser.add_argument('--codex-bin', type=Path)
    parser.add_argument('--notify-queue', type=Path)
    parser.add_argument('--notify-cmd')
    args = parser.parse_args(argv)
    try:
        goals = load_backlog(args.backlog)
    except ValidationError as exc:
        print(f'agent-flow-backlog: {exc}', file=sys.stderr)
        return 2
    result = run_backlog(args.repo, args.work_dir, goals, auto_apply=args.auto_apply, resume=args.resume,
                         stop_on_failure=not args.continue_on_failure, records_db=args.records_db,
                         auth_source=args.auth_source, codex_bin=args.codex_bin,
                         notify_queue=args.notify_queue, notify_cmd=args.notify_cmd)
    print(json.dumps(result, sort_keys=True, separators=(',', ':')))
    return int(result['status'] != 'passed')


if __name__ == '__main__':
    raise SystemExit(main())
