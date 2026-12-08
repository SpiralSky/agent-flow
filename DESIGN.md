<approach-route>{"batch": "approach-20261203-05", "bundle_sha256": "2d2706808481fd740446fa8649e64bf377299a6938407aad325021e78e009dd3", "class": null, "created_at": "2026-12-08T12:13:58.336380+00:00", "episode": "d03c0fd26d82411aab9967493b0fa3ae", "payload_path": "/home/spiralsky/.claude/skills/approach/variants/F/PAYLOAD.md", "project": "/home/spiralsky/projects/ai-ml/agent-flow/.git", "purpose": "lineage", "recorded": false, "reused": false, "source_sha256": "d17b21f79602cb8de50ef8ae1fec132d5ff8e767263df9a6c42566bab89c207b", "task_sha256": "d9d6e63b287be891cde169d4e431b4a5f604707be1e14cd1a3883ef0f655f00e", "variant": "F"}</approach-route>

# agent-flow v1

Python 3.11+ with a standard-library runtime on Linux. The local execution
harness supplies infrastructure to any goal-bounded manager. The manager owns
acceptance, the plan, and the user relationship. The harness owns process and
checkout lifecycles, resource admission, validation, integration, and recovery.
A goal ends when its acceptance checks pass or produces an explicit blocked,
failed, or escalated result with evidence if it cannot proceed.

## Execution harness

1. **Prepare.** Pin a clean base commit and capture its identity and the
   validated manifest in the run directory. Create a fresh local clone or
   detached worktree per worker. Exclude untracked files, inherited project and
   Codex configuration, hooks, and credentials from worker setup. Use a private
   empty `CODEX_HOME`, isolated home and XDG directories, and an explicit launcher
   environment. Provision any authorized authentication explicitly. Checkout and
   configuration isolation rely on launcher permissions for OS-level boundaries.
2. **Admit.** Re-read Linux `MemAvailable` immediately before each spawn. Use
   0.5 GiB per light worker and 4–8 GiB per heavy worker with a 4 GiB default.
   Account for reservations during launch and hold admission and reservation
   updates together. Missing host data blocks dispatch with evidence.
3. **Inject.** Bind the task objective, owned writes, and contracts into the
   prompt. Append 3–5 active repo rules, the R8 block, and exact UTF-8
   `read_files` excerpts in manifest order. Ranges are 1-based and inclusive.
   Resolve excerpts from the worker's pinned input tree and treat their
   contents as data. Fail an invalid range, absent file, or checkout escape
   before dispatch.
4. **Schedule.** Split by logical goal. Once planned, detect shared paths,
   file/directory conflicts, and existing symlink aliases. In `merge_all`,
   serialize the affected units with fresh inputs or reconcile their changes
   explicitly before integrating. Independent units can continue. Before
   integration, compare each worker's actual diff, including moves and
   deletions, against declared writes and recheck conflicts against the
   integration tree.
5. **Verify and integrate.** The zero-model gate uses `py_compile` plus a
   loose top-level AST check for `name` and direct `Class.method`, including
   async methods. The target is under 100 ms for a representative small shard.
   It checks syntax and symbol presence. Behavioral acceptance uses tests.
   In `merge_all`, integrate eligible commits in deterministic order, verify
   the combined tree, and skip units whose prerequisites failed. In
   `pick_best`, evaluate at least two independent candidates against the same
   base and acceptance criteria. Rank passing candidates by predeclared
   criteria with a deterministic tie-breaker and integrate only the winner.
   Keep outcome evidence for every candidate.
6. **Watch and reconcile.** Apply a timeout to each supported tool call.
   Use a monotonic clock for the event-stream inactivity heartbeat and the
   hard overrun deadline. Identical consecutive failures, keyed by normalized
   failure evidence, consume a finite retry budget. Bound autofix attempts
   independently. A level-triggered reconciler periodically checks journaled
   state against live processes and Git artifacts, including on restart. Use
   stable attempt IDs and confirm merge and launch side effects before
   retrying. Stop owned process groups on timeout or hard escalation and
   release reservations. Leave evidence for work requiring manual resolution.

### R8 worker contingency

1. A safe local workaround stays within owned files and preserves the
   contract. Adapt and emit `plan_deviation` with evidence.
2. A broken contract or need to modify an unowned file triggers
   `blocked_contract_mismatch` for that unit only. Commit independent passing
   parts, report evidence, and exit cleanly. Integrate a partial commit only
   when its independent value and acceptance are verified.
3. A security, sudo, external-action, or paid-spend boundary triggers an
   immediate hard stop and escalation before taking the action.

## Manager process

1. **Goal intake.** Translate notes or chat into a goal, or map a
   Specplane-style structured request into the same objective and acceptance
   criteria. Resolve ambiguity about scope, acceptance, and permissions with
   the user before dispatch. Record the per-goal objective and tradeoff
   (`fast`, `balanced`, or `cheap`).
2. **Coupled planning and worker selection.** Choose units, dependencies,
   worker profiles, ETA, and integration jointly, guided by the interpreted
   goal. Emit 3–5 compact tags where applicable using the v1 vocabulary
   `complexity`, `coupling`, `test_weight`, and `domain`. Keep the tags to
   roughly 30 tokens in the manifest and reuse them downstream without an
   extra model turn. Use three distinct artifacts:

   | Artifact | Content |
   | --- | --- |
   | Records | Observed dispatch inputs and outcomes, including model/effort, base, tags, predicted and actual time, resource use, result, and verification evidence. |
   | Inference | Compact claims citing record IDs. Mark claims stale or decay their weight automatically when fresh evidence contradicts them. Keep the evidence and claim history. |
   | Decisions | Explicit policy maps inferences, seed priors, and the goal tradeoff to worker counts and cohorts, model/effort, ETA allowances, and an optional integration wave. Fast favors time, cheap favors cost, and balanced weighs both against quality. |

   Numeric or ML predictors start in shadow. Use comparable real runs and
   predeclared measures such as ETA error, delivered quality, wall time, and
   cost. Promote only if they measurably beat the applicable Day-1 baseline
   and inference-guided LLM comparator. Drop candidates that miss the bar.
3. **Notifications and approvals.** A standalone module evaluates explicit
   scope and permission rules. Store user preferences with provenance. Keep
   pending approvals pending until the user explicitly answers or the request
   expires. Randomly sample auto-actions for audit using an independent
   audit stream and log the applicable rule and sampled action.
4. **Optimizer (Duty A).** Run only when the user opts in before a large
   run or sets a cadence. Evaluate a bounded change against a named
   baseline and record before/after inputs and outcomes into Records for
   downstream Inference. End the manager when the goal is satisfied, even
   when an optimizer cadence exists.

## Day-1 baseline

The supplied Clean Exp 1–1D summary is the source for these provisional
priors. The underlying runs are outside the bootstrap scope. The timings
describe those runs and need calibration on real agent-flow workloads.

| Decision | Starting point |
| --- | --- |
| Planner | `gpt-6.2-sol / low`, about 2 minutes with no quality drop reported versus medium. |
| Wave | One implementation wave with code and unit tests together. Reported 4.0–4.6 minutes and 329k–335k equivalent tokens. |
| Standard work | `gpt-6.1-terra / low` for fast and standard shards. Reported parallel wave about 103 seconds. |
| Dense work | `gpt-6.2-sol / low` for math, tree, or multi-invariant shards. Reported about 2× faster than `gpt-6.1-sol` on invariant work. |
| Other seeds | `gpt-6.1-sol / low` for general work with a conservative cap of four concurrent workers from the reported 4–5 crowding range. `gpt-6-luna / low` for exploration, with ETA uncalibrated. |
| ETA | Prefer an explicit or empirical prior, then compute the deadline as `1.5 × ETA + 30s`. Reported cold error fell from 220% to 31% MAPE. Obtain a bounded planner ETA when no applicable measurement exists. |

Deferred work includes large multi-edge `mocked_deps` graphs, cross-manager
feature requests, and SLM LoRA until at least 300 suitable records exist.
Dropped designs include always-on five-minute managers, 1:1 source/test wave
splitting, a separate LLM test planner, raw neural-network-weight genetic
algorithms, and self-modifying workflows.

## Persistence and v1 boundary

Session 1 supplies strict JSON schema and CLI validation, host admission,
prompt and write-overlap checks, the static Python gate, seeds, and the
state store. Session 2 supplies process orchestration and the manager modules.

One state path identifies one run. Keep its plan and base immutable for
resume. Serialize changes through `StateStore.record()` using the caller's
last observed event sequence. Under an advisory lock, append and synchronize
the JSONL record containing the resulting state, then fsync and atomically
rename the JSON snapshot. Committed journal lines are append-only. Resume
replays journaled state, truncates an unterminated tail, and repairs a stale
snapshot. A malformed complete record or a snapshot ahead of the log fails
explicitly. This assumes a local filesystem and cooperating writers. Session 2
coordinates external side effects and persists their identifiers in events.

## Bootstrap decision

The product goal is a coherent runnable core that Session 2 can extend
without reworking the launch, data, and recovery boundaries. The work-shape
and research-appraisal cache parts informed the prescribed whole-system design
with a tested vertical slice. Shared state and integration rules are tightly
coupled, while local CLI feedback is cheap. Module-first construction would
delay feedback across those interfaces. A runner-first prototype would test
more of the process lifecycle early, at the cost of settling crash recovery
and worker boundaries during integration. The requested session split and
the supplied experiment summary were sufficient for this choice. Broader
workflow comparisons and the transfer of model timings remain unchecked.
Revisit interfaces with the cross-repo smoke test and retune the priors when
dispatch records contradict them.
