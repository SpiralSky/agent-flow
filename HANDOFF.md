# Agent-flow handoff

This handoff reflects the CLI and implementation at `6843cfe`.
[DESIGN.md](DESIGN.md) remains the specification; [README.md](README.md)
contains additional examples.

## Run and resume

```bash
agent-flow run --repo /path/to/repo --run-dir /path/to/private/run \
  --goal-file goal.txt --acceptance 'The test suite passes' \
  --verify-cmd 'python3 -m unittest discover -s tests' --auth-source /path/to/auth.json
```

Use `--acceptance` once per criterion. The default ID is derived from the repository,
run directory, and goal inputs. `--model` and `--effort` set worker profiles.
`--planner-model` and `--planner-effort` control planning. `--manifest` skips
planning when the objective, criteria, and tradeoff match the frozen plan.
The verifier's combined stdout and stderr become evidence in the run journal.
The tradeoff defaults to `balanced`, the planner profile to `gpt-6.2-sol / low`,
and the positive finite `--tool-timeout` to 180 seconds. Repeat `--env KEY=VAL`
to supply worker and verifier environment overrides; the last value for a key wins.
An executable Codex binary is required; `--codex-bin` selects it and
`--auth-source` selects a readable auth file or directory containing `auth.json`.

Resume with `agent-flow resume /path/to/private/run`. It reads the frozen
`manifest.json` and `run_config.json`, including the original repository, run
ID and environment overrides, and does not plan again. The config stores the
auth source path, not credential contents. Resume accepts overrides for
`--verify-cmd`, `--tool-timeout`, `--codex-bin`, `--auth-source`,
`--records-db`, `--model`, `--effort`, `--planner-model`, and
`--planner-effort`. Keep the saved plan and repository consistent. Run and
resume print a JSON summary and return 0 for passed, 1 for other run statuses,
and 2 for invalid input or operational errors.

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

In `merge_all`, a unit may specify a nonnegative `integration_wave`; lower
waves integrate first among eligible units. Dependencies and declared write
overlaps take precedence over wave priority. Equal priorities use the existing
deterministic topological order, which breaks available-unit ties by unit ID.
Unspecified waves sort after specified waves when the policy is disabled.
`DecisionPolicy.integration_wave` defaults to `false`; when enabled, a unit
without an explicit wave uses its dependency depth (roots have depth zero).
When the policy is disabled and no units specify waves, the legacy integration
order is preserved. Version 1 manifests and saved runs that omit the field
remain compatible. Wave priority affects integration order, not the goal object
or `pick_best` selection.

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

## CLI operations

All commands below refer to the unified `agent-flow` parser; from a source
checkout use `PYTHONPATH=src python3 -m agent_flow`. Output is JSON except
`diff`, which emits Git output. `validate-manifest PATH` validates a plan and
reports write conflicts; `check-contracts REPO MANIFEST` checks Python syntax
and declared symbols and exits 1 on failures. `inspect-state STATE_PATH` reads
the latest durable state. `check-host` reports live available memory and the
light and heavy admission thresholds.

`diff RUN_DIR [--patch]` reads the accepted integration ref against the pinned
base, showing a stat by default. `apply RUN_DIR [--repo TARGET] [--dry-run]`
fast-forwards a clean target to a passed run's accepted commit; the target
defaults to the saved repository. It refuses a dirty, non-passed or
non-fast-forward case, and reports an already applied commit. Dry run previews
without modifying the target.

`report RUN_DIR [--records-db PATH]` reports durable state, worker usage,
record counts and available timing and planner usage. `status RUN_DIR
[--records-db PATH]` reports run status, unit counts, combined token totals
and pending approvals; absent durable state reports `planning`. `records DB`
returns counts and journal run IDs; `history DB` summarizes run statuses,
attempts, timings and failure reasons. These inspection commands are read-only;
records defaults to `RUN_DIR/records.sqlite` for a run unless a shared database
is supplied.

`portfolio EXPERIMENTS_DIR [--json] [--records-db PATH]` reads immediate
subdirectories with `state.json` or `backlog_state.json` (run state wins if both
exist). Each directory counts once: `passed` is passed, `pending` and `running`
are running, and `stopped`, `failed`, `blocked`, and `escalated` are failed;
unknown statuses are errors. Total counts all discovered directories. The default
plain-text output and `--json` include pending approvals and at most five active
or failed items, ordered by snapshot modification time descending, then directory
name ascending. Passed items are excluded. For example:

```bash
agent-flow portfolio experiments
agent-flow portfolio experiments --json
agent-flow portfolio experiments --records-db /path/to/approvals.sqlite
```

Without `--records-db`, approval counts come from `approvals.sqlite` in each
discovered directory and in backlog child run directories named by results or
the current run ID. Paths are deduplicated and missing databases count as zero.
With the option, only the supplied database is used for pending approvals.
Discovery and database reads do not modify artifacts.

`batch SPEC [--max-parallel N] [--records-db PATH] [--auth-source PATH]
[--codex-bin BIN]` runs a JSON list of independent items concurrently (CLI
default N=2, minimum 1). Each item requires unique `run_id`, `repo`, `run_dir`,
`goal_file`, a nonempty `acceptance` list, and `verify_cmd`; relative paths
resolve against the spec directory. Optional profiles and `tradeoff` are
forwarded. It exits 1 if any item fails, 2 on invalid input.

`backlog SPEC [--repo PATH] [--work-dir PATH] [--auto-apply]
[--continue-on-failure] [--records-db PATH] [--auth-source PATH]
[--codex-bin BIN] [--notify-queue PATH]` executes a JSON list sequentially.
Each item supplies unique `run_id`, `goal`, `acceptance`, and `verify_cmd`, and
may supply profiles, `tradeoff`, and an `env` string mapping. The repository
defaults to the current directory, and the work directory to `SPEC.runs` beside
the spec. Passed runs are skipped; failures stop execution unless continued.
Auto-apply fast-forwards each newly passed run before the next goal. The command
returns 1 if any goal fails, 2 on invalid input. Standalone batch and backlog
modules also exist, with different argument conventions.

Backlog progress is atomically replaced at `WORK_DIR/backlog_state.json`; each
run is under `WORK_DIR/RUN_ID`. The snapshot has `schema_version` 1, `status`
(`running`, then `passed` or `stopped`), `current_run_id`, `total`, `passed`,
`skipped`, `failed`, and ordered `results` with `run_id`, `status`, `applied`,
and `error`. Results start `not_run` and become `passed`, `skipped_passed`, or
`failed`; unprocessed goals remain `not_run`. The current ID is set before a
goal and null between goals and at completion. `status WORK_DIR` returns this
snapshot only when `state.json` is absent; run state takes precedence when
both exist. If neither exists it follows ordinary run status.

`approvals RUN_DIR` lists pending requests from `approvals.sqlite`; an existing
run without that database returns an empty list without creating it. Respond
with `approve RUN_DIR REQUEST_ID --allow --actor NAME` or `--deny` instead of
`--allow`, then resume. `notify RUN_DIR --queue-file PATH` exports pending
requests to a local Markdown queue with response commands, preserving existing
content. It reports pending, exported and skipped counts and deduplicates exact
complete approval IDs already represented by queue entries; a lock serializes
cooperating exporters. `backlog --notify-queue PATH` exports after each executed
goal, including failures. This is a file export, not external delivery.

## ETA calibration

`calibrate DB` reads journal records without changing the database and reports
sample count, mean absolute error, median elapsed/estimate ratio and scaled mean
absolute error overall, by model/effort, and by repository/model/effort. It pairs
a positive finite raw launch ETA (falling back to the recorded ETA for older
records) and model/effort with the first valid nonnegative elapsed duration for
the same run, unit and attempt. Empty groups have null metrics. The repository
key is the lexically smallest root commit of the repository's HEAD history.

Managed runs use the selected Records database for calibration. For a matching
repository, model and effort, at least five samples and a positive finite median
ratio yield a multiplier clamped to 0.25–2.0; otherwise it is 1.0. Missing or
unreadable calibration data falls back to 1.0. At launch the runner applies a
non-unit multiplier to the raw ETA with a 30-second minimum, then computes the
deadline from the policy. Launch records retain the raw ETA, multiplier,
adjusted ETA and repository key; `report` exposes per-unit timing. A shared
`--records-db` makes history across runs available. Python callers can supply
`eta_scale` (or the legacy `eta_calibrator`) or disable scaling with
`eta_scale=None`. The `calibrate` command itself only reports metrics.

## Verification

Run `python3 tests/run_tests.py` from the repository root. It discovers sorted
`tests/test_*.py` module names, launches each in a separate `python -m unittest`
process from the repository root with tests and src added to `PYTHONPATH`, and
runs them concurrently through a default-sized thread pool. As modules finish,
it prints PASS or FAIL and duration; failed modules include captured stdout and
stderr. It then prints module totals and wall time, returning 1 if any module
failed and 0 otherwise. This is a module count, not a test count.

On 2026-12-09, `python3 tests/run_tests.py` passed 16 modules, with 0
failed, in 19.24 seconds. The existing tests include offline fake-Codex CLI runs, resume and apply,
backlog progress and notification exports, calibration and managed launches,
and cross-repository scheduling and recovery. See `tests/` for their scope.

## Remaining gaps against DESIGN.md

- Goal interpretation and behavioral acceptance remain caller responsibilities.
  The approval inbox is local. Interactive chat intake and notification
  delivery require an application adapter.
- Authorization receipts and isolated Git and worker environments support
  cooperating local workers. OS-level filesystem, network, and credential
  restrictions depend on launcher permissions. The watchdog stops reported
  R8 boundaries and process groups.
- Optimizer cadence is evaluated on manager invocation. Shadow promotion
  has no automatic effect on worker selection. Per-repository ETA scaling uses observed records, but real workload data is still
  needed to validate the Day-1 priors and qualify broader predictors.
