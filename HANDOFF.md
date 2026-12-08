# Session 2 handoff

Use [DESIGN.md](DESIGN.md) as the v1 specification. Its opening receipt
identifies the approach episode. The Session 1 core lives in `src/agent_flow`.
Run `PYTHONPATH=src python3 -m unittest discover -s tests -v` first. Keep
execution Linux-local, Python 3.11+, and stdlib-only.

The Session 1 workspace exposed `.git` as read-only. The ignored local
`.agent-flow/session-1-initial.bundle` holds the verified initial `main`
commit for import into this checkout when its Git metadata is writable.

## Integrate against these interfaces

| Core | Session 2 use |
| --- | --- |
| `PlanManifest`, `TaskUnit`, `Goal` | Use strict JSON decoding. Freeze the exact manifest and base commit per run. Respect dependencies and compact planner tags. |
| `StateStore`, `RunState` | Initialize sequence zero with `RunState.for_manifest`. Pass a proposed state with the last observed sequence to `record`, then keep the returned state. Use `resume` before retries after ambiguous writes. |
| `TelemetryRecord` | `StateStore.events()` exposes ordered journal entries. `data` accepts scalar values. Use stable attempt IDs, commit IDs and evidence references for side-effect reconciliation. |
| `harness` | Call `build_codex_home`, `worker_environment`, `check_admission`, `build_prompt`, `detect_write_conflicts(repo=...)`, and `check_contracts`. Check actual Git changes before integrating. |
| `seeds`, `DecisionPolicy` | Use `eta_prior_seconds` and `deadline_seconds`. Request a bounded plan ETA for an unknown prior. |

## Work packages

- **`runner.py`** Build the scheduler, local Git checkout/merge adapters, and
  a replaceable worker process adapter. Prepare both execution modes from
  pinned commits, coordinate memory reservations, record attempts and their
  outcomes, and enforce ownership and contracts. For `merge_all`, test
  dependency failures and overlap order. For `pick_best`, test that losing
  candidates never enter the accepted tree. Implement per-tool and heartbeat
  timeouts, the ETA deadline, consecutive identical failure detection, and
  bounded autofix inside owned paths. Persist intent before side effects and
  use the level-triggered reconciler to settle interrupted launches or merges.
  Test that an R8 block affects only the responsible unit and its dependents.
- **`impact.py`** Trace deterministic blast radius from changed paths and
  local Python import edges to transitive dependents and associated tests.
  Use sorted output, support package-relative imports, and expose unresolved
  dynamic edges so callers can widen verification. Include cycle coverage.
- **`records.py`** Store immutable dispatch/outcome evidence linked by stable
  IDs. Expose ingestion from journal and optimizer, cited inference updates
  with deterministic decay on contradiction, and a separate decision mapping
  from active inference plus goal tradeoff to cohorts and policy. Test
  replay deduplication, contradiction aging, and shadow evaluation fields.
- **`approvals.py`** Expose explicit allow, hold, and escalate decisions.
  Persist requests, explicit responses, preferences and random audit outcomes
  with rule and actor provenance. Test pending, expired, denied, and authorized
  requests. Keep actions held while a request is unanswered.
- **`optimizer.py`** Accept explicit pre-run opt-in or user cadence, fix the
  baseline and evaluation measures, run bounded comparisons, and write both
  sides to records. Test disabled behavior, opt-in, and idempotent evaluation
  records. Wire goal intake, coupled planning, and final goal acceptance
  around the runner in the Session 2 entry point.

Runner and impact can begin against the core. The records and approvals
interfaces can be built alongside them. Agree on their callable interfaces
before wiring optimizer and the Session 2 entry point. Keep process and Git
adapters injectable so the smoke test exercises real repositories with
scripted workers and no credentials or network calls.

## Cross-repo smoke test

Create two disposable Git repositories with different layouts and initialize
a run for each using the public entry point. Exercise `merge_all` on one
(dependency, write overlap, and recovery after a simulated crash) and
`pick_best` on the other (two viable candidates, a deterministic winner).
Verify the accepted tree, caller checkout integrity, clean worker environments,
persistent records, and journal replay. Include an R8 boundary hold and
confirm it remains held across restart until an explicit response. Finish
with the existing unit command and the smoke test, then record measured
runtime and any gaps against the v1 spec.
