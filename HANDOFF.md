# Session 4 handoff

Session 4 adds a standalone run command and repository inspection to the
Codex adapters at `3d1d475`. [DESIGN.md](DESIGN.md) remains the specification.

## Run and resume

```bash
agent-flow run --repo /path/to/repo --run-dir /path/to/private/run \
  --goal-file goal.txt --acceptance 'The test suite passes' \
  --verify-cmd 'python3 -m unittest discover -s tests' --auth-source /path/to/auth.json
```

Use `--acceptance` once per criterion. Reuse the same arguments to resume,
including `--run-id` if supplied. The default ID is derived from the repository,
run directory, and goal inputs. `--model` and `--effort` set worker profiles.
`--planner-model` and `--planner-effort` control planning. `--manifest` skips
planning when the objective, criteria, and tradeoff match the frozen plan.
The verifier's combined stdout and stderr become evidence in the run journal.

Use `agent_flow.manager.run_goal()` on Linux with Python 3.11+ and local Git
support for `merge-tree --write-tree`. No Python dependencies are required.
Pass notes with explicit acceptance criteria, a structured request, or a
`Goal`. Supply a `PlanManifest` or a planner callable that accepts the goal
and a `Decision`. Set `eta_seconds` for units without an applicable seed.
Supply a verifier callable that accepts a checkout path and the manifest and
returns `Verification(passed, evidence, score=0)`.

Pass `LocalProcesses(argv)` for a single worker command or
`LocalProcesses(command_for_attempt)` for a per-unit command. Each command
runs in a separate checkout and receives its bound prompt on stdin. Use stable
`tool_id` values in JSON `tool_start` and `tool_end` events. An optional
`tool` name identifies that tool across attempts. Plain output and JSON events
both count as heartbeat activity. Report local workarounds with
`plan_deviation`. Report an R8 stop with `boundary` and its `scope` and
`reason`, or `blocked_contract_mismatch` and its `reason`. A contract stop may
include `partial_paths`. Those changes require a separate `verify_partial`
callback before integration.

For Codex, pass `CodexProcesses(config)` and optionally
`codex_planner(config, repo=repo)` from `agent_flow.codex`. The planner uses
the committed `HEAD` files in a read-only sandbox with separate model and
effort settings. Omit `repo` for an empty planner workspace. Workers use the
unit profile resolved by the runner from the plan and decision policy, with
CLI overrides applied when supplied. See the [README example](README.md#run-with-codex).
`CodexConfig` supplies the worker profile fallback for unprofiled attempts.
`extra_args` apply to workers.

Each launch seeds a clean private `CODEX_HOME` with a minimal config and an
optional mode-`0600` copy of `auth.json`. The worker attempt directory holds
`codex_events.jsonl` and, when reported, token counts in `usage.json`. Codex
tool events feed the existing watchdogs. Report R8 events as standalone JSON
lines in agent messages.

Use a run directory outside the caller checkout or under an ignored directory
such as `.agent-flow/`. Keep the run directory, run ID, Git repository, and
plan consistent on restart. The local approval inbox is
`Approvals(run_dir / "approvals.sqlite").requests()`. Record an explicit
answer with `respond(request_id, allow=..., actor=...)`, then resume the same
run. The runner passes a scoped approval receipt to the next attempt. Work
that does not depend on a held unit can continue.

Inspect the result via `RunResult.state`, `RunResult.commit`, and
`RunResult.integration_repo`. The integration repository keeps its checkout
pinned to the base. Its `agent-flow-accepted` ref advances as units integrate.
Use the final run status to determine whether the combined tree passed
acceptance. In `pick_best`, the largest passing verifier score wins, with
lexical unit ID as the tie-breaker. Candidate and outcome evidence stays in
the journal and Records.

## Delivered

- `impact.py` traces local Python import closure and associated tests, with
  unresolved dynamic edges surfaced for callers choosing verification scope.
- `records.py` deduplicates journal and optimizer evidence and keeps cited
  inference revisions, contradiction decay, and tradeoff-specific policy
  decisions. Shadow scoring requires predeclared measures, matched completed
  run groups, and improvement over both comparators.
- `approvals.py` persists requests, preferences, explicit answers, and sampled
  auto-action audit outcomes with rule and actor provenance.
- `runner.py` and `_worker.py` implement the local Git and process adapters,
  parallel scheduling, admission, ownership and contract gates, watchdogs,
  and journal-based launch and integration recovery.
- `optimizer.py` runs opt-in bounded comparisons and stores both outcomes.
  `manager.py` implements goal intake, plan selection, execution, and final
  acceptance through the public Python API.

## Verification

The Session 1 baseline passed 25 tests in 0.552 seconds. The requested
`PYTHONPATH=src python3 -m unittest discover -s tests -v` passed all 44 tests
in 20.033 seconds on Python 3.14.9. The same suite passed all 44 tests in
18.368 seconds on Python 3.11.15.
The cross-repo test creates two disposable repositories and uses scripted
local workers. It verifies dependency and overlap ordering, launch and merge
evidence, merge recovery, an R8 hold across restart, deterministic
candidate selection, isolated worker configuration, and caller checkout
integrity. It uses no credentials or network calls.

Session 3 exercises the Codex adapter offline with a fake CLI, including
home isolation, commit integration, tool timeout, R8 signals, usage
capture, and planner validation. The verified bundle at
`.agent-flow/session-3-codex-adapter.bundle` carries the Session 3 commit on
`main` and its v1 ancestry.

Session 4 exercises committed-tree inspection with a dirty caller checkout,
shell verification success and failure, and Java integration from a frozen
manifest. Its verified bundle is `.agent-flow/session-4-planner-cli.bundle`.

## Remaining gaps against DESIGN.md

- Goal interpretation and behavioral acceptance remain caller responsibilities.
  The approval inbox is local. Interactive chat intake and notification
  delivery require an application adapter.
- The optional integration-wave policy field is recorded for planners.
  The runner currently integrates in dependency and overlap order.
- Authorization receipts and isolated Git and worker environments support
  cooperating local workers. OS-level filesystem, network, and credential
  restrictions depend on launcher permissions. The watchdog stops reported
  R8 boundaries and process groups.
- Optimizer cadence is evaluated on manager invocation. Shadow promotion
  has no automatic effect on worker selection. Real workload data is still
  needed to calibrate the Day-1 priors and qualify predictors.
