# agent-flow

A goal-bounded local agent orchestration framework. The harness validates
plans, schedules isolated local workers, integrates verified changes, and
recovers from the run journal. See [DESIGN.md](DESIGN.md) for the architecture
and [HANDOFF.md](HANDOFF.md) for the public `agent_flow.manager.run_goal()`
entry point and resume instructions.

## Run from a checkout

Use Python 3.11 or later on Linux. Source execution and tests use the standard
library and require no package installation.

```bash
export PYTHONPATH=src
python3 -m agent_flow validate-manifest plan.json
python3 -m agent_flow check-contracts . plan.json
python3 -m agent_flow inspect-state .agent-flow/run/state.json
python3 -m agent_flow report .agent-flow/run
python3 -m agent_flow digest .agent-flow/run
python3 -m agent_flow status .agent-flow/run
python3 -m agent_flow approvals .agent-flow/run
python3 -m agent_flow notify .agent-flow/run --queue-file approvals.md
# Use a request_id from the pending array in either response command:
python3 -m agent_flow approve .agent-flow/run REQUEST_ID --allow --actor alice
python3 -m agent_flow approve .agent-flow/run REQUEST_ID --deny --actor alice
python3 -m agent_flow check-host
python3 -m unittest discover -s tests -v
python3 tests/run_tests.py  # Fast parallel test runner
```

Commands emit JSON on stdout, except `diff`, which prints Git output, and
`digest` and `portfolio`, which print plain text by default. Exit code 0 indicates a successful command,
1 indicates a non-passing run or contract failure, and 2 indicates invalid
input or an operational error. Write overlaps are reported by
`validate-manifest` for scheduling.
`check-host` reports the live 0.5 and 4 GiB default thresholds per worker.

`report` prints a JSON run summary with `status`, `unit_statuses`,
`token_totals` across worker attempts, and `record_counts` by kind. When planner
usage is available, `planner_token_totals` reports its four token counts separately;
older runs without planner usage omit that field. By default, runs
store records in `<run-dir>/records.sqlite`. Pass `--records-db PATH` to `run`
to use a shared database, and pass the same option to `report` to count its
records. Shared database counts include all runs in that database; report
state and usage still come from the selected run directory. When timing is
available, `timing.estimated_seconds` sums the initial launch estimate for
each unit, while `timing.elapsed_seconds` sums the first recorded duration for
each unit attempt, including retries. Both are rounded to two decimal places.

`agent-flow digest <dir> [--records-db PATH]` prints a read-only plain-text
overview of a single run directory or a backlog work directory:

```bash
agent-flow digest .agent-flow/run
agent-flow digest backlog.json.runs --records-db /path/to/records.sqlite
```

If `<dir>/backlog_state.json` exists, digest uses it as a backlog snapshot;
otherwise it treats the directory as a single run. It reports status and unit
counts for a run, or status and total, passed, skipped, and failed goal counts
for a backlog. It also reports pending approvals and any available reasons from
the journal or backlog results. When timing evidence exists, it shows estimated
and actual seconds; a missing side is shown as `unavailable`. Backlog timing,
approvals, and journal reasons are collected from the listed child runs, so
incomplete progress can have limited detail. A run without durable state reports
`planning`. The optional records database is opened read-only and validated;
its counts are not included in the digest. An explicit missing or invalid database
is an error. A missing directory prints an error to stderr and exits with code 2.

`agent-flow portfolio <experiments-dir> [--json] [--records-db PATH]` gives a
read-only overview of an experiments directory:

```bash
agent-flow portfolio experiments
agent-flow portfolio experiments --json
agent-flow portfolio experiments --records-db /path/to/approvals.sqlite
```

It discovers immediate subdirectories containing `state.json` or
`backlog_state.json`, counting each as one run or backlog; if both exist,
`state.json` takes precedence. Total is the number discovered. `passed` counts
status `passed`; `running` includes `pending` and `running`; `failed` includes
`stopped`, `failed`, `blocked`, and `escalated`. Unknown statuses are errors.
The default output lists the counts, pending approvals, and up to five recent
active or failed items. These items are ordered by snapshot modification time,
newest first, with directory name breaking ties; passed items are excluded.
`--json` emits the same information as `total`, `passed`, `running`, `failed`,
`pending_approvals`, and `recent_items`.

By default, pending approvals are summed from each discovered directory's
`approvals.sqlite` and, for backlogs, the databases in child run directories
named by results or the current run ID. Database paths are deduplicated and
missing databases contribute zero. `--records-db` instead uses only the supplied
database for pending approvals, despite the option's name. Databases are read
without modification.

`diff RUN_DIR` shows a Git diff stat from the pinned base to the accepted integration commit; add `--patch` to show the patch. The command is read-only. Both `diff` and `apply` automatically recognize the alternate Git directory layout described below.

`agent-flow apply <run-dir> [--repo <target>] [--dry-run]` applies a passed run's
accepted commit to a clean target Git working tree by fast-forward. `run_dir` is
the path to the run directory; `--repo` specifies the target path and defaults
to `settings['repo']` in `run_dir / 'run_config.json'`. The `--dry-run` flag
previews the result without changing the target. A non-passed run, dirty target,
or target that cannot fast-forward is refused with an explanation on stderr and
exit code 2. If the target already matches the accepted commit, the command exits
0 with `already_applied: true` and leaves the target unchanged.

On success, stdout contains compact, sorted JSON: `applied` is true unless this
is a dry run (including when already applied), `dry_run` records whether the flag
was set, `already_applied` indicates whether the target already matched, `repo`
is the resolved target path, `before` is its original HEAD commit, and `after`
is the accepted commit (the proposed HEAD for a dry run).

`status` prints the current durable run status, counts of units by status, combined
worker and planner token totals, and the number of pending approvals. A run
without durable state reports `planning`. Pass `--records-db PATH` when using
a shared records database; status queries leave run artifacts and databases unchanged.

Inspect a records database read-only with:

```bash
agent-flow records /path/to/records.sqlite
```

Its JSON contains `record_counts` by kind and distinct journal `run_ids` in
most-recent insertion order. `report` and `records` open databases read-only.

Inspect recorded shadow scoring and optimizer evidence with:

```bash
agent-flow shadow-status /path/to/records.sqlite
```

The compact JSON contains `shadow_candidates`, each with a `declaration_id`,
`declaration`, and recorded `evaluations` in insertion order. Each evaluation
includes its `record_id`, `evaluation_id`, `result`, full `payload`,
`matched_group_count` (the length of its recorded `matched_run_ids`), and
`promotion_ready`, which is true when its recorded result is `promote`. A
candidate's `promotion_ready` reflects its latest recorded evaluation; the
top-level `promotion_ready` is true if any candidate is ready. A candidate
without an evaluation is not ready.

Optimizer evidence remains visible independently in `optimizer_comparisons`,
which contains each `evaluation_id`, its `intent_id` and `intent`, and its
recorded `before` and `after` sides when available. Each side includes a
`record_id` and `payload`; missing intent or sides are null. Optimizer records
that cannot be correlated appear in `uncorrelated_optimizer` with their
`record_id` and `payload`. Optimizer evidence does not determine promotion
readiness.

The command opens the Records database in SQLite read-only mode. If the database
is missing, it exits with status 2, reports an error on stderr, and does not
create the database or its parent directories.

Summarize run history from a Records database without changing it:

```bash
agent-flow history /path/to/records.sqlite
```

On success, `history` prints one compact JSON document. Its `runs` are ordered
by the most recent journal insertion for each run and include the latest durable
status, unit count, and count of distinct launched attempt IDs. The document also
contains `total_runs`, `counts_by_status`, and `top_failure_reasons`, which counts
worker failure events by nonempty reason, ordered by descending count and then
reason alphabetically. A missing database is not created; operational errors go
to stderr. Each run also includes the same `timing` totals described above.

Compare ETA estimates with observed attempt durations in a records database:

```bash
PYTHONPATH=src python3 -m agent_flow calibrate /path/to/records.sqlite
```

Calibration pairs a valid positive launch estimate with the first valid
nonnegative elapsed duration for the same run, unit, and attempt. The launch
must include a model and effort. The compact JSON reports four metrics:
`sample_count` is the number of pairs; `mae_seconds` is the mean absolute
error between estimates and durations; `median_ratio` is the median of
elapsed divided by estimated seconds; and `scaled_mae_seconds` is the mean
absolute error after multiplying estimates by that median ratio. With no
samples, the count is zero and the other metrics are null.

The top-level metrics pool all samples and calculate their own median ratio;
`groups` contains the same metrics separately for each model and effort pair.
This is a read-only shadow analysis: it opens the database read-only and does
not change journal data, live seeds, policy, or scheduling. A missing database
is not created.

`agent-flow approvals <run-dir>` inspects pending requests in
`<run-dir>/approvals.sqlite` and prints JSON shaped as
`{"pending_count": N, "pending": [...]}`. Use a pending request's `request_id`
with `agent-flow approve <run-dir> REQUEST_ID` to respond, as shown above.
Specify exactly one of the mutually exclusive `--allow` and `--deny` flags and
provide the required `--actor`. A successful response prints its response ID
as a JSON string.

If the run directory exists but has no approvals database, `approvals` prints
`{"pending_count": 0, "pending": []}` and exits 0 without creating a database.
If `<run-dir>` does not exist, it exits 2.

`agent-flow notify <run-dir> --queue-file <path>` exports pending approvals to
a Markdown queue, preserving existing content. Its JSON reports `pending_count`
for all pending requests, `exported_count` for newly added entries,
`skipped_count` for requests already in the queue, and `queue_file` for the
supplied queue path. Repeating the export skips complete approval IDs already
present in the queue, so it does not add duplicate entries. A missing run
directory exits 2 without creating the queue.

Optionally pass an adapter command to receive newly exported approvals:

```bash
agent-flow notify .agent-flow/run --queue-file approvals.md \
  --notify-cmd 'python3 /path/to/notify_adapter.py'
```

The command is split into arguments using shell-style quoting and executed
without a shell. After the queue is successfully written and its lock released,
the adapter runs once per export when `exported_count > 0`. Its stdin is a JSON
object containing only the newly exported approvals, for example:

```json
{"approvals": [{"approval_id": "request-1", "kind": "shell", "prompt": "Run command?"}]}
```

The adapter has a 10-second timeout. The notify JSON result includes a
`notification` object with `status`: `success`, `nonzero_exit`, `timeout`,
`error`, or `skipped` when nothing was exported. Exit statuses include
`returncode`; an execution error includes `error`. The queue remains the
deduplication record: subsequent exports do not re-notify approvals already in
the queue, even if the adapter failed or timed out.

## Run with Codex

Use a clean Git checkout and a private run directory. agent-flow automatically
supports repositories with their Git directory at `<repo>/.local/git` when
`<repo>/.git` is absent or an empty directory, as in `./gitw`-wrapped repos
such as monifactory-additions. A populated `.git` directory or a `.git` pointer
file takes precedence. The usual clean-tree and fast-forward requirements apply
to this layout as well. The verification command
runs in an isolated checkout of the integration candidate. For example, in a
Java project with a Gradle wrapper:

```bash
agent-flow run --repo /path/to/java-project --run-dir /path/to/private/run \
  --goal 'Add tests for empty requests' --acceptance 'The Gradle test suite passes' \
  --verify-cmd './gradlew test' --auth-source /path/to/auth.json
```

From a source checkout, use `PYTHONPATH=src python3 -m agent_flow run` with the
same flags. Use `--goal-file` to read the objective from a file. Pass
`--manifest plan.json` to skip planning, with goal text, acceptance criteria,
and tradeoff matching the manifest. The JSON summary reports the status and
the commit in the separate integration repository.

`--tool-timeout SECONDS` sets the maximum time for a tool call; it must be a
positive finite number and defaults to 180 seconds.

Repeat `--env KEY=VAL` to override environment variables for verification in
both worker and integration checkouts. Each item must contain `=` and a
non-empty key; the value may be empty. An invalid item exits with code 2. For
example, when verifying a different Python repository with its own environment:

```bash
agent-flow run --repo /path/to/project --run-dir /path/to/private/run \
  --goal 'Update the package' --acceptance 'Tests pass' \
  --verify-cmd 'python -m pytest' \
  --env 'PATH=/path/to/project/.venv/bin:/usr/bin:/bin' \
  --env 'VIRTUAL_ENV=/path/to/project/.venv' \
  --env 'PYTHONPATH=/path/to/project/src'
```

Use paths appropriate to the target repository and its verification command.
The `extra_env` mapping is persisted in `run_config.json` and restored by
`agent-flow resume`.

To resume a saved run:

```bash
agent-flow resume /path/to/private/run
```

The run directory must contain the frozen `manifest.json` and
`run_config.json` saved by `run`. The configuration stores the run settings,
including the auth source path when supplied, but not credential contents.
Resume uses these saved settings and manifest. You can override the auth source,
verification command, or tool timeout, for example:

```bash
agent-flow resume /path/to/private/run --auth-source /path/to/auth.json \
  --verify-cmd './gradlew test' --tool-timeout 300
```

Resume produces the same JSON summary and exit codes as `run`.

For Python callers, pass the Codex adapters and your verifier to the entry
point. Set `launcher_path` explicitly if the Codex executable or its
dependencies are outside the runner's default PATH.

```python
from agent_flow.codex import CodexConfig, CodexProcesses, codex_planner
from agent_flow.manager import run_goal

config = CodexConfig(auth_source="/path/to/clean-codex-home/auth.json",
                     launcher_path="/path/to/codex/bin:/usr/bin:/bin")
result = run_goal(repo, run_dir, run_id, goal, planner=codex_planner(config, repo=repo),
                  processes=CodexProcesses(config), verify=verify)
```

The planner inspects a temporary snapshot of committed `HEAD` in a read-only
sandbox. Use a frozen `PlanManifest` when you already have a plan. Declare
`contracts` only for Python files. The adapter copies only the explicitly
supplied auth file.

## Batch and backlog

`agent-flow batch SPEC` runs independent items concurrently. `SPEC` is a path
to a JSON list; relative `repo`, `run_dir`, and `goal_file` paths are resolved
against the spec's directory. Each item requires `run_id`, `repo`, `run_dir`,
`goal_file`, a non-empty `acceptance` list, and `verify_cmd`. It may also set
`model`, `effort`, `planner_model`, `planner_effort`, and `tradeoff`.

For example, `batch.json` can contain:

```json
[
  {
    "run_id": "project-a",
    "repo": "project-a",
    "run_dir": "runs/project-a",
    "goal_file": "goals/project-a.txt",
    "acceptance": ["Tests pass"],
    "verify_cmd": "python3 -m unittest"
  }
]
```

```bash
agent-flow batch batch.json --max-parallel 2 --records-db /path/to/records.sqlite
```

`--max-parallel` is an integer of at least 1 and defaults to 2. Optional
`--records-db PATH`, `--auth-source PATH`, and `--codex-bin STRING` are passed
to the runs. The command prints a JSON result to stdout and exits 0 if all
items passed, 1 otherwise, or 2 on validation error.

`agent-flow backlog SPEC [--repo PATH] [--work-dir PATH]` runs goals sequentially.
`--repo` selects the target repository and defaults to `Path.cwd()` (the current
working directory). `--work-dir` selects the directory for run artifacts and
defaults to `spec.with_name(spec.name + '.runs')`, beside the spec. Without
`--work-dir`, run directories are `SPEC.runs/<run_id>` and the progress snapshot
is `SPEC.runs/backlog_state.json`; for example, `backlog.json.runs/first` and
`backlog.json.runs/backlog_state.json`. With `--work-dir PATH`, they are
`PATH/<run_id>` and `PATH/backlog_state.json`, respectively. Without `--resume`,
a previously passed run is skipped. By default execution stops
on failure; `--continue-on-failure` sets `stop_on_failure` to false. The
`--auto-apply` flag applies each successful run to the repository before the
next goal. Both flags are boolean switches (`store_true`). Optional
`--records-db PATH`, `--auth-source PATH`, and `--codex-bin STRING` are passed
to the runs.

To resume a backlog using its progress snapshot:

```bash
agent-flow backlog backlog.json --work-dir /path/to/runs --resume --auto-apply
```

When present, `--resume` loads `work_dir/backlog_state.json` and matches prior
results by `run_id`. It preserves a prior `passed` result; with `--auto-apply`,
it preserves it only if `applied` is also true. Remaining pending, failed, and
`not_run` goals are processed in the current spec's order. A passed but
unapplied goal is also processed when auto-apply is enabled. If a saved run
has passed and is eligible for application, resume can apply it without
executing it again. If the snapshot is absent, there are no prior results to
preserve and resume processes the current spec from the start. Progress updates
replace the snapshot atomically. Resume retains the existing failure handling:
execution stops on failure by default, or continues with
`--continue-on-failure`.

An overseer can read `work_dir/backlog_state.json` to monitor `run_backlog()`.
For the standalone `python3 -m agent_flow.backlog` entry point, it is
`<work-dir>/backlog_state.json`, under the directory supplied with
`--work-dir`.

To read backlog progress through the CLI, point `status` at the work directory:

```bash
agent-flow status backlog.json.runs
# Or, when using --work-dir /path/to/runs:
agent-flow status /path/to/runs
```

When `<dir>/backlog_state.json` exists and `<dir>/state.json` does not,
`agent-flow status <dir>` prints the backlog snapshot. If `state.json` exists,
ordinary run status takes precedence, even if a backlog snapshot also exists.
If neither file exists, status follows the ordinary run status path. Status is
read-only.

Each snapshot is a complete JSON file written to a temporary file in the same
directory and atomically replaced at the destination. The overseer can reread
it as execution proceeds. `run_backlog()` publishes a `running` snapshot
before each goal with `current_run_id` set to that goal's ID, and another
afterward with `current_run_id` set to null. It then publishes a terminal
snapshot with `current_run_id` null; an empty backlog gets only that terminal
snapshot. A snapshot contains:

- `schema_version`: `1`.
- `status`: `running` during execution, then `passed` if no goal failed or
  `stopped` if any goal failed, including when execution continued after a failure.
- `current_run_id`: the goal being processed, or null between goals and at completion.
- `total`: the number of goals; `passed`, `skipped`, and `failed` count results
  with statuses `passed`, `skipped_passed`, and `failed`, respectively.
- `results`: one entry per goal in input order, containing `run_id`, `status`,
  `applied`, and `error`. Status starts as `not_run`, becomes `skipped_passed`
  for a previously passed run, `passed` on success, or `failed` on error.
  `applied` is true only after a successful auto-apply; `error` is null unless
  the goal failed, when it contains the error text. Goals left unprocessed after
  a stop remain `not_run`.

For example, `backlog.json` can contain:

```json
[
  {
    "run_id": "first",
    "goal": "Add a greeting helper",
    "acceptance": ["The greeting tests pass"],
    "verify_cmd": "python3 -m unittest",
    "env": {"PYTHONPATH": "/path/to/project/src"}
  },
  {
    "run_id": "second",
    "goal": "Document the greeting helper",
    "acceptance": ["The documentation describes the helper"],
    "verify_cmd": "python3 -m unittest"
  }
]
```

```bash
cd /path/to/project
agent-flow backlog backlog.json --auto-apply --continue-on-failure \
  --notify-queue /path/to/approvals.md \
  --notify-cmd 'python3 /path/to/notify_adapter.py'
```

Backlog items can also set `model`, `effort`, `planner_model`,
`planner_effort`, and `tradeoff`. An optional `env` mapping accepts non-empty
string keys and string values; each entry is forwarded to `agent-flow run` as
`--env KEY=VAL`, preserving the value. With `--notify-queue PATH`, pending
approvals are exported to the Markdown queue when a goal finishes or stops with
pending approvals. Add `--notify-cmd` with `--notify-queue` to invoke the adapter
under the same rules described above; `--notify-cmd` alone does not export or
notify. Each executed goal's `notification` status appears in its entry in the
JSON result's `results` array and in `backlog_state.json`. Adapter failures do
not change the goal outcome. The command prints a JSON result to stdout
and exits 0 if all goals passed (including previously passed goals), 1
otherwise, or 2 on validation error. The standalone module entry points
`python3 -m agent_flow.batch` and `python3 -m agent_flow.backlog` remain
available; their argument conventions differ from the unified commands.

## Example manifest

```json
{
  "schema_version": 1,
  "goal": {
    "goal_id": "example",
    "source": "structured",
    "objective": "Add a greeting helper",
    "acceptance_criteria": ["greet returns a greeting for the supplied name"],
    "tradeoff": "balanced"
  },
  "mode": "merge_all",
  "active_rules": [
    "Support Python 3.11 and later.",
    "Use the standard library.",
    "Run the unit tests before reporting completion."
  ],
  "units": [
    {
      "unit_id": "greeting",
      "objective": "Write and test the greeting helper",
      "write_files": ["greeting.py", "tests/test_greeting.py"],
      "read_files": [{"path": "README.md", "start_line": 1, "end_line": 4}],
      "contracts": [{"path": "greeting.py", "provides": ["greet"]}],
      "tags": {"complexity": "low", "coupling": "low", "domain": "python"}
    }
  ]
}
```

Create `greeting.py` with a top-level `greet` function before running
`check-contracts` on this example. For run state, initialize a snapshot
through `StateStore.initialize(RunState.for_manifest(run_id, plan))`. The
store adds `.events.jsonl` and `.lock` siblings to the snapshot path.
