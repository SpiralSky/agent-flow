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
python3 -m agent_flow check-host
python3 -m unittest discover -s tests -v
```

Each command emits JSON on stdout. Exit code 0 indicates a successful command,
1 indicates a contract failure, and 2 indicates invalid input or an operational
error. Write overlaps are reported by `validate-manifest` for scheduling.
`check-host` reports the live 0.5 and 4 GiB default thresholds per worker.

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
