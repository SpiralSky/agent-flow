"""Execute a sequence of goal runs, optionally applying each successful run."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .schema import JsonModel, ValidationError, _identifier, load_json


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

    def validate(self):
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
                records_db: Path | None = None, auth_source: Path | None = None,
                codex_bin: Path | None = None, execute_goal=None, apply_goal=None) -> dict:
    repo, work_dir = Path(repo), Path(work_dir)

    def execute(item, repository, run_dir):
        command = [sys.executable, '-m', 'agent_flow', 'run', '--repo', str(repository),
                   '--run-dir', str(run_dir), '--run-id', item.run_id, '--goal', item.goal]
        for criterion in item.acceptance:
            command.extend(['--acceptance', criterion])
        command.extend(['--verify-cmd', item.verify_cmd])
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
    results = []
    stopped = False
    for item in goals:
        result = {'run_id': item.run_id, 'status': 'not_run', 'applied': False, 'error': None}
        results.append(result)
        if stopped:
            continue
        run_dir = work_dir / item.run_id
        try:
            state_path = run_dir / 'state.json'
            if state_path.exists() and json.loads(state_path.read_text(encoding='utf-8')).get('status') == 'passed':
                result['status'] = 'skipped_passed'
                continue
            outcome = execute_goal(item, repo, run_dir)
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
    failed = sum(r['status'] == 'failed' for r in results)
    return {'status': 'stopped' if failed else 'passed', 'total': len(goals),
            'passed': sum(r['status'] == 'passed' for r in results),
            'skipped': sum(r['status'] == 'skipped_passed' for r in results),
            'failed': failed, 'results': results}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--work-dir', required=True, type=Path)
    parser.add_argument('--backlog', required=True, type=Path)
    parser.add_argument('--auto-apply', action='store_true')
    parser.add_argument('--continue-on-failure', action='store_true')
    parser.add_argument('--records-db', type=Path)
    parser.add_argument('--auth-source', type=Path)
    parser.add_argument('--codex-bin', type=Path)
    args = parser.parse_args(argv)
    try:
        goals = load_backlog(args.backlog)
    except ValidationError as exc:
        print(f'agent-flow-backlog: {exc}', file=sys.stderr)
        return 2
    result = run_backlog(args.repo, args.work_dir, goals, auto_apply=args.auto_apply,
                         stop_on_failure=not args.continue_on_failure, records_db=args.records_db,
                         auth_source=args.auth_source, codex_bin=args.codex_bin)
    print(json.dumps(result, sort_keys=True, separators=(',', ':')))
    return int(result['status'] != 'passed')


if __name__ == '__main__':
    raise SystemExit(main())
