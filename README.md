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
python3 -m agent_flow status .agent-flow/run
python3 -m agent_flow approvals .agent-flow/run
python3 -m agent_flow approve .agent-flow/run REQUEST_ID --allow --actor alice
python3 -m agent_flow approve .agent-flow/run REQUEST_ID --deny --actor alice
python3 -m agent_flow check-host
python3 -m unittest discover -s tests -v
```

Each command emits JSON on stdout. Exit code 0 indicates a successful command,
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
state and usage still come from the selected run directory.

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
to stderr.

`approvals`
prints the JSON list of requests persisted in `<run-dir>/approvals.sqlite`;
use a request's `request_id` with `approve` to respond. Specify exactly one of
the mutually exclusive `--allow` and `--deny` flags and provide the required
`--actor`. A successful response prints its response ID as a JSON string.

## Run with Codex

Use a clean Git checkout and a private run directory. The verification command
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
