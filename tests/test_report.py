import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent_flow.approvals import Approvals
from agent_flow.report import format_digest, eta_multiplier, calibrate_eta, run_status, summarize_history, summarize_run, summarize_shadow, summarize_portfolio
from agent_flow.records import Records
from agent_flow.schema import RunState, ValidationError
from agent_flow.state import StateStore


class ReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / "run"
        self.store = StateStore(self.run_dir / "state.json")
        self.initial = self.store.initialize(RunState("run", "goal", {"first": "pending", "second": "pending"}))

    def report(self, directory):
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        return subprocess.run(
            [sys.executable, "-m", "agent_flow", "report", str(directory)],
            capture_output=True, text=True, env=env, timeout=5,
        )

    def assert_report(self, expected):
        result = self.report(self.run_dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n")

    def test_portfolio_discovery_counts_and_order(self):
        root = self.root / "portfolio"
        root.mkdir()
        for name, status in (("a", "pending"), ("b", "running"), ("c", "failed"),
                             ("d", "blocked"), ("e", "escalated"), ("f", "passed")):
            store = StateStore(root / name / "state.json")
            state = store.initialize(RunState(name, "goal", {"u": "pending"}))
            store.record(replace(state, status=status), "update")
            os.utime(root / name / "state.json", ns=(100, 100))
        backlog = root / "z"
        backlog.mkdir()
        (backlog / "backlog_state.json").write_text(json.dumps({"status": "stopped", "results": []}))
        os.utime(backlog / "backlog_state.json", ns=(200, 200))
        # A run snapshot wins over a backlog snapshot in the same directory.
        (root / "f" / "backlog_state.json").write_text(json.dumps({"status": "failed"}))
        (root / "ignored").mkdir()
        (root / "ignored" / "nested").mkdir()
        result = summarize_portfolio(root)
        self.assertEqual({k: result[k] for k in ("total", "passed", "running", "failed")},
                         {"total": 7, "passed": 1, "running": 2, "failed": 4})
        self.assertEqual(result["recent_items"], [
            {"directory": "z", "kind": "backlog", "status": "stopped"},
            *[{"directory": name, "kind": "run", "status": status} for name, status in
              (("a", "pending"), ("b", "running"), ("c", "failed"), ("d", "blocked"))]])
        self.assertEqual(result["pending_approvals"], 0)
        json.dumps(result, allow_nan=False)

    def test_portfolio_approval_sources_are_read_only_and_deduplicated(self):
        root = self.root / "portfolio"
        backlog = root / "backlog"
        backlog.mkdir(parents=True)
        (backlog / "backlog_state.json").write_text(json.dumps({"status": "running",
            "results": [{"run_id": "child"}, {"run_id": "child"}, {"run_id": "../outside"},
                        {"run_id": "escape"}], "current_run_id": "current"}))
        outside = self.root / "outside"
        outside.mkdir()
        (backlog / "escape").symlink_to(outside, target_is_directory=True)
        for directory in (backlog, backlog / "child", backlog / "current", outside):
            directory.mkdir(exist_ok=True)
            Approvals(directory / "approvals.sqlite").request(
                str(directory), scope="local", reason="consent", rule="R8", actor="worker")
        external = self.root / "external.sqlite"
        Approvals(external).request("external", scope="local", reason="consent", rule="R8", actor="worker")
        before = {p: p.read_bytes() for p in self.root.rglob("*.sqlite")}
        self.assertEqual(summarize_portfolio(root)["pending_approvals"], 3)
        self.assertEqual(summarize_portfolio(root, records_db=external)["pending_approvals"], 1)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*.sqlite")})

    def test_status_state_usage_and_approvals(self):
        zero = {"input_tokens": 0, "cached_input_tokens": 0,
                "output_tokens": 0, "reasoning_output_tokens": 0}
        missing = self.root / "missing"
        self.assertEqual(run_status(missing), {"status": "planning", "unit_counts": {},
                         "token_totals": zero, "pending_approvals": 0})
        self.assertFalse(missing.exists())
        self.assertEqual(run_status(self.run_dir)["unit_counts"], {"pending": 2})

        running = self.store.record(replace(self.initial, status="running",
            unit_statuses={"first": "running", "second": "pending"}), "dispatch")
        self.assertEqual(run_status(self.run_dir)["unit_counts"], {"running": 1, "pending": 1})
        finished = replace(running, status="passed", unit_statuses={"first": "passed", "second": "passed"})
        with patch.object(self.store, "_write_snapshot", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.store.record(finished, "finished")
        attempt = self.run_dir / "attempt-first-1"
        attempt.mkdir()
        (attempt / "usage.json").write_text(json.dumps({"input_tokens": 10, "output_tokens": 2}))
        self.assertEqual(run_status(self.run_dir)["token_totals"],
                         {**zero, "input_tokens": 10, "output_tokens": 2})
        (attempt / "usage.json").unlink()
        planner = self.run_dir / "planner_usage.json"
        planner.write_text(json.dumps({"input_tokens": 3, "reasoning_output_tokens": 4}))
        self.assertEqual(run_status(self.run_dir)["token_totals"],
                         {**zero, "input_tokens": 3, "reasoning_output_tokens": 4})
        (attempt / "usage.json").write_text(json.dumps({"input_tokens": 10, "output_tokens": 2}))
        approvals = Approvals(self.run_dir / "approvals.sqlite")
        details = dict(scope="local", reason="consent", rule="R8", actor="worker")
        approvals.request("pending", **details)
        approvals.request("resolved", **details)
        approvals.respond("resolved", allow=True, actor="user")
        result = run_status(self.run_dir)
        self.assertEqual(result, {"status": "passed", "unit_counts": {"passed": 2},
            "token_totals": {"input_tokens": 13, "cached_input_tokens": 0,
                             "output_tokens": 2, "reasoning_output_tokens": 4},
            "pending_approvals": 1})

    def test_latest_durable_state_usage_and_record_counts(self):
        running = self.store.record(replace(self.initial, status="running"), "dispatch")
        latest = replace(running, status="failed", unit_statuses={"first": "failed", "second": "passed"})
        with patch.object(self.store, "_write_snapshot", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.store.record(latest, "finished")
        snapshot = self.store.state_path.read_bytes()
        journal = self.store.event_path.read_bytes()
        self.assertEqual(self.store.inspect().status, "failed")

        for name, usage in (
            ("attempt-first-1", {"input_tokens": 10, "cached_input_tokens": 3, "output_tokens": 4}),
            ("attempt-first-2", {"input_tokens": 7, "output_tokens": 2, "reasoning_output_tokens": 1}),
            ("attempt-second-1", {}),
        ):
            attempt = self.run_dir / name
            attempt.mkdir()
            (attempt / "usage.json").write_text(json.dumps(usage), encoding="utf-8")
        (self.run_dir / "attempt-no-usage").mkdir()
        (self.run_dir / "usage.json").write_text('{"input_tokens":999}', encoding="utf-8")
        nested = self.run_dir / "other" / "attempt-nested"
        nested.mkdir(parents=True)
        (nested / "usage.json").write_text('{"input_tokens":999}', encoding="utf-8")
        (self.run_dir / "attempt-file").write_text("not a directory", encoding="utf-8")

        (self.run_dir / "planner_usage.json").write_text(json.dumps({
            "input_tokens": 100, "cached_input_tokens": 20,
            "output_tokens": 30, "reasoning_output_tokens": 4,
        }), encoding="utf-8")
        records = Records(self.run_dir / "records.sqlite")
        records.add("observation", "one", {"value": 1})
        records.add("observation", "two", {"value": 2})
        records.add("decision", "one", {"value": 3})
        self.assert_report({
            "status": "failed", "unit_statuses": {"first": "failed", "second": "passed"},
            "token_totals": {"input_tokens": 17, "cached_input_tokens": 3,
                             "output_tokens": 6, "reasoning_output_tokens": 1},
            "planner_token_totals": {"input_tokens": 100, "cached_input_tokens": 20,
                                     "output_tokens": 30, "reasoning_output_tokens": 4},
            "record_counts": {"observation": 2, "decision": 1},
        })
        self.assertEqual(self.store.state_path.read_bytes(), snapshot)
        self.assertEqual(self.store.event_path.read_bytes(), journal)

    def test_missing_usage_and_database_remain_absent(self):
        (self.run_dir / "attempt-1").mkdir()
        database = self.run_dir / "records.sqlite"
        self.assertFalse(database.exists())
        self.assert_report({
            "status": self.initial.status, "unit_statuses": self.initial.unit_statuses,
            "token_totals": {"input_tokens": 0, "cached_input_tokens": 0,
                             "output_tokens": 0, "reasoning_output_tokens": 0},
            "record_counts": {},
        })
        self.assertFalse(database.exists())

    def test_shadow_empty_missing_and_read_only(self):
        database = self.root / "shadow.sqlite"
        Records(database)
        before = database.read_bytes()
        self.assertEqual(summarize_shadow(database), {
            "optimizer_comparisons": [], "uncorrelated_optimizer": [],
            "shadow_candidates": [], "promotion_ready": False})
        self.assertEqual(database.read_bytes(), before)
        missing = self.root / "absent" / "records.sqlite"
        with self.assertRaises(ValidationError):
            summarize_shadow(missing)
        self.assertFalse(missing.parent.exists())

    def test_shadow_evidence_and_optimizer_comparisons(self):
        database = self.root / "shadow.sqlite"
        records = Records(database)
        intent = {"evaluation_id": "opt", "candidate": "new"}
        intent_id = records.add("optimizer_intent", "opt", intent)
        before_id = records.add("optimizer", ("opt", "before"), {"duration": 4})
        records.add("optimizer", ("other", "after"),
                    {"evaluation_id": "other", "side": "after", "status": "failed"})
        orphan = records.add("optimizer", "orphan", {"duration": 9})
        declarations = {name: records.declare_shadow(name, {"duration": "lower"}, minimum_samples=2)
                        for name in ("promoted", "dropped", "pending")}
        def add(name, result, groups):
            payload = {"evaluation_id": name, "declaration_id": declarations[name],
                       "result": result, "matched_run_ids": groups}
            return records.add("shadow", payload, payload)
        add("promoted", "shadow", [["a", "b", "c"]])
        promoted = add("promoted", "promote", [["a", "b", "c"], ["d", "e", "f"]])
        add("dropped", "promote", [])
        add("dropped", "drop", [["x", "y", "z"]])
        before = database.read_bytes()
        report = summarize_shadow(database)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(report, summarize_shadow(database))
        json.dumps(report, allow_nan=False)
        self.assertTrue(report["promotion_ready"])
        comparisons = {row["evaluation_id"]: row for row in report["optimizer_comparisons"]}
        self.assertEqual(comparisons["opt"]["intent_id"], intent_id)
        self.assertEqual(comparisons["opt"]["before"]["record_id"], before_id)
        self.assertIsNone(comparisons["opt"]["after"])
        self.assertIsNone(comparisons["other"]["intent"])
        self.assertEqual(report["uncorrelated_optimizer"][0]["record_id"], orphan)
        candidates = {row["declaration_id"]: row for row in report["shadow_candidates"]}
        self.assertFalse(candidates[declarations["pending"]]["promotion_ready"])
        self.assertEqual(candidates[declarations["pending"]]["evaluations"], [])
        self.assertFalse(candidates[declarations["dropped"]]["promotion_ready"])
        evaluation = candidates[declarations["promoted"]]["evaluations"][-1]
        self.assertEqual((evaluation["record_id"], evaluation["matched_group_count"],
                          evaluation["promotion_ready"]), (promoted, 2, True))

    def test_history_summarizes_persisted_runs(self):
        first = self.store.record(replace(self.initial, status="running"), "launch_intent",
                                  data={"attempt_id": "a"})
        first = self.store.record(first, "worker_failure", data={"reason": "timeout"})
        first = self.store.record(first, "launch_intent", data={"attempt_id": "b"})
        first = self.store.record(replace(first, status="failed"), "worker_failure",
                                  data={"reason": "timeout"})
        second_store = StateStore(self.root / "second" / "state.json")
        second = second_store.initialize(RunState("second", "goal", {"only": "pending"}))
        second = second_store.record(second, "launch_intent", data={"attempt_id": "c"})
        second = second_store.record(replace(second, status="passed"), "worker_failure",
                                     data={"reason": "other"})
        database = self.root / "history.sqlite"
        records = Records(database)
        records.ingest_journal(self.store)
        records.ingest_journal(second_store)
        self.assertEqual(summarize_history(database), {
            "total_runs": 2,
            "runs": [
                {"run_id": "second", "status": "passed", "unit_count": 1,
                 "attempt_count": 1, "failure_reasons": ["other"],
                 "timing": {"estimated_seconds": 0.0, "elapsed_seconds": 0.0}},
                {"run_id": "run", "status": "failed", "unit_count": 2,
                 "attempt_count": 2, "failure_reasons": ["timeout"],
                 "timing": {"estimated_seconds": 0.0, "elapsed_seconds": 0.0}},
            ],
            "counts_by_status": {"passed": 1, "failed": 1},
            "top_failure_reasons": [{"reason": "timeout", "count": 2},
                                    {"reason": "other", "count": 1}],
        })

    def test_history_collects_blocked_reasons_and_ignores_invalid_reasons(self):
        state = self.initial
        for event, reason in (
            ("worker_failure", "shared"),
            ("r8_contract_blocked", "shared"),
            ("r8_contract_blocked", "zeta"),
            ("integration_blocked", "alpha"),
            ("integration_blocked", "shared"),
            ("r8_contract_blocked", False),
            ("integration_blocked", 42),
        ):
            state = self.store.record(state, event, data={"reason": reason})
        state = self.store.record(state, "integration_blocked", data={})
        database = self.root / "blocked.sqlite"
        records = Records(database)
        records.ingest_journal(self.store)
        records.add("journal", "empty-reason", {"run_id": "run", "sequence": 999,
                    "event": "worker_failure", "data": {"reason": ""}})

        history = summarize_history(database)
        self.assertEqual(history["runs"][0]["failure_reasons"], ["alpha", "shared", "zeta"])
        self.assertEqual(history["top_failure_reasons"], [
            {"reason": "shared", "count": 3},
            {"reason": "alpha", "count": 1},
            {"reason": "zeta", "count": 1},
        ])

    def test_timing_uses_initial_estimates_and_each_attempt_once(self):
        state = self.initial
        for event, unit, data in (
            ("launch_intent", "first", {"attempt_id": "a", "raw_eta_seconds": 2.468,
                                        "eta_seconds": 1.234, "eta_multiplier": 0.5,
                                        "repo_key": "repo"}),
            ("stop_intent", "first", {"attempt_id": "a", "elapsed_seconds": 0.334}),
            ("worker_failure", "first", {"attempt_id": "a", "elapsed_seconds": 99}),
            ("launch_intent", "first", {"attempt_id": "b", "eta_seconds": 99,
                                        "raw_eta_seconds": 98, "eta_multiplier": 2,
                                        "repo_key": "other"}),
            ("capture_intent", "first", {"attempt_id": "b", "elapsed_seconds": 0.334}),
            ("candidate_ready", "first", {"attempt_id": "b", "elapsed_seconds": 0.334}),
            ("launch_intent", "second", {"attempt_id": "c", "eta_seconds": 2.344}),
            ("contract_stop_intent", "second", {"attempt_id": "c", "elapsed_seconds": 0.334}),
            ("r8_contract_blocked", "second", {"attempt_id": "c", "elapsed_seconds": 0.334}),
        ):
            state = self.store.record(state, event, unit_id=unit, data=data)
        timing = {"estimated_seconds": 3.58, "elapsed_seconds": 1.0}
        before = self.store.event_path.read_bytes()
        report = summarize_run(self.run_dir)
        self.assertEqual(report["timing"], timing)
        self.assertEqual(report["unit_timings"], {
            "first": {"raw_eta_seconds": 2.468, "eta_seconds": 1.234,
                      "eta_multiplier": 0.5, "elapsed_seconds": 0.67, "repo_key": "repo"},
            "second": {"raw_eta_seconds": 2.344, "eta_seconds": 2.344,
                       "eta_multiplier": 1.0, "elapsed_seconds": 0.33, "repo_key": None},
        })
        database = self.root / "timing.sqlite"
        records = Records(database)
        records.ingest_journal(self.store)
        other = StateStore(self.root / "other" / "state.json")
        other_state = other.initialize(RunState("other", "goal", {"first": "pending"}))
        other_state = other.record(other_state, "launch_intent", unit_id="first",
                                   data={"attempt_id": "a", "eta_seconds": 0})
        other.record(other_state, "worker_failure", unit_id="first",
                     data={"attempt_id": "a", "elapsed_seconds": 0})
        self.assertEqual(summarize_run(self.root / "other")["timing"],
                         {"estimated_seconds": 0.0, "elapsed_seconds": 0.0})
        records.ingest_journal(other)
        runs = summarize_history(database)["runs"]
        self.assertEqual([run["timing"] for run in runs],
                         [{"estimated_seconds": 0.0, "elapsed_seconds": 0.0}, timing])
        self.assertEqual(self.store.event_path.read_bytes(), before)

    def test_history_missing_database_stays_absent(self):
        database = self.root / "missing" / "history.sqlite"
        with self.assertRaises(ValidationError):
            summarize_history(database)
        self.assertFalse(database.exists())
        self.assertFalse(database.parent.exists())

    def test_calibrate_eta_groups_attempts_and_sequence(self):
        database = self.root / "calibration.sqlite"
        records = Records(database)
        def add(run, sequence, event, unit, **data):
            records.add("journal", (run, sequence), {"run_id": run, "sequence": sequence,
                        "event": event, "unit_id": unit, "data": data})

        # Insert out of order to ensure journal sequence determines the observation.
        add("r1", 3, "candidate_ready", "u", attempt_id="a", elapsed_seconds=99)
        add("r1", 1, "launch_intent", "u", attempt_id="a", eta_seconds=10, model="m", effort="low")
        add("r1", 2, "capture_intent", "u", attempt_id="a", elapsed_seconds=20)
        add("r1", 4, "launch_intent", "u", attempt_id="b", eta_seconds=20, model="m", effort="low")
        add("r1", 5, "worker_failure", "u", attempt_id="b", elapsed_seconds=0)
        add("r2", 1, "launch_intent", "u", attempt_id="a", eta_seconds=10, model="a", effort="high")
        add("r2", 2, "capture_intent", "u", attempt_id="a", elapsed_seconds=10)
        before = database.read_bytes()
        self.assertEqual(calibrate_eta(database), {
            "sample_count": 3, "mae_seconds": 10, "median_ratio": 1,
            "scaled_mae_seconds": 10,
            "groups": [
                {"model": "a", "effort": "high", "sample_count": 1,
                 "mae_seconds": 0, "median_ratio": 1, "scaled_mae_seconds": 0},
                {"model": "m", "effort": "low", "sample_count": 2,
                 "mae_seconds": 15, "median_ratio": 1, "scaled_mae_seconds": 15},
            ], "by_repo": []})
        self.assertEqual(database.read_bytes(), before)
        json.dumps(calibrate_eta(database), allow_nan=False)

    def test_calibrate_eta_skips_invalid_and_incomplete_pairs(self):
        database = self.root / "invalid.sqlite"
        records = Records(database)
        sequence = 0
        def add(event, attempt, **data):
            nonlocal sequence
            sequence += 1
            payload = {"run_id": "r", "sequence": sequence, "event": event,
                       "unit_id": "u", "data": {"attempt_id": attempt, **data}}
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("INSERT INTO history VALUES (?, ?, ?)",
                           ("journal", str(sequence), json.dumps(payload)))
        for attempt, eta, model, effort in (("zero", 0, "m", "e"),
                ("negative", -1, "m", "e"), ("infinite", float("inf"), "m", "e"),
                ("nan", float("nan"), "m", "e"), ("model", 1, "", "e"),
                ("effort", 1, "m", "")):
            add("launch_intent", attempt, eta_seconds=eta, model=model, effort=effort)
            add("capture_intent", attempt, elapsed_seconds=1)
        add("capture_intent", "orphan", elapsed_seconds=1)
        add("launch_intent", "missing", eta_seconds=1, model="m", effort="e")
        add("launch_intent", "valid", eta_seconds=4, model="m", effort="e")
        for elapsed in (None, -1, float("nan"), float("inf"), True, 2, 8):
            add("capture_intent", "valid", elapsed_seconds=elapsed)
        self.assertEqual(calibrate_eta(database), {"sample_count": 1, "mae_seconds": 2,
            "median_ratio": 0.5, "scaled_mae_seconds": 0,
            "groups": [{"model": "m", "effort": "e", "sample_count": 1,
                        "mae_seconds": 2, "median_ratio": 0.5, "scaled_mae_seconds": 0}], "by_repo": []})

    def test_calibrate_eta_empty_and_missing_database(self):
        database = self.root / "empty.sqlite"
        Records(database)
        self.assertEqual(calibrate_eta(database), {"sample_count": 0, "mae_seconds": None,
                         "median_ratio": None, "scaled_mae_seconds": None, "groups": [], "by_repo": []})
        missing = self.root / "absent" / "records.sqlite"
        with self.assertRaises(ValidationError):
            calibrate_eta(missing)
        self.assertFalse(missing.parent.exists())

    def test_repository_calibration_and_managed_launch(self):
        from agent_flow.manager import run_goal
        from agent_flow.runner import Limits, LocalGit, LocalProcesses, Verification
        from agent_flow.schema import Goal, PlanManifest, TaskUnit
        from test_smoke_cross_repo import RULES, create_repo, worker

        repo = create_repo(self.root, "repo", {"file.txt": "initial"})
        repo_key = LocalGit().root_commit(repo)
        records = Records(self.root / "history.sqlite")
        unit = TaskUnit("unit", "work", (), model="gpt-6.1-terra", eta_seconds=100)
        goal = Goal("calibration", "work", ("done",))
        for key, elapsed, count in ((repo_key, 300, 5), ("a-repo", 10, 5), ("z-repo", 50, 4)):
            for i in range(count):
                run = f"{key}-{i}"
                for seq, event, data in ((1, "launch_intent", {"raw_eta_seconds": 100, "eta_seconds": 20,
                        "repo_key": key, "model": unit.model, "effort": unit.effort}),
                        (2, "finished", {"elapsed_seconds": elapsed})):
                    records.add("journal", (run, seq), {"run_id": run, "sequence": seq, "event": event,
                                "unit_id": "unit", "data": {"attempt_id": "a", **data}})
        rows = calibrate_eta(records.path)["by_repo"]
        self.assertEqual([row["repo_key"] for row in rows], sorted([repo_key, "a-repo", "z-repo"]))
        self.assertEqual(next(row for row in rows if row["repo_key"] == repo_key)["median_ratio"], 3)
        def lookup(key, **kwargs):
            return eta_multiplier(records.path, repo_key=key, model=unit.model, effort=unit.effort, **kwargs)
        self.assertEqual(lookup(repo_key), 2.0)
        self.assertEqual(lookup("a-repo"), 0.25)
        self.assertEqual(lookup("z-repo"), 1.0)
        self.assertEqual(lookup("unseen"), 1.0)
        self.assertEqual(eta_multiplier(None, repo_key=repo_key, model=unit.model, effort=unit.effort), 1.0)
        self.assertEqual(eta_multiplier(self.root / "missing", repo_key=repo_key, model=unit.model, effort=unit.effort), 1.0)
        self.assertEqual(eta_multiplier(records.path, repo_key="", model=unit.model, effort=unit.effort), 1.0)
        meminfo = self.root / "meminfo"
        meminfo.write_text("MemAvailable: 16000000 kB\n")
        for name, options, expected in (("default", {}, 2.0), ("none", {"eta_scale": None}, 1.0),
                                        ("override", {"eta_scale": lambda *_: 0.5}, 0.5),
                                        ("legacy", {"eta_calibrator": lambda *_: 0.75}, 0.75)):
            directory = self.root / name
            result = run_goal(repo, directory, name, goal, planner=PlanManifest(goal, (unit,), RULES),
                processes=LocalProcesses(lambda _: worker("pass")), verify=lambda *_: Verification(True, "ok"),
                records=records, meminfo=meminfo, limits=Limits(poll_seconds=0.01), **options)
            self.assertEqual(result.run.state.status, "passed")
            launch = next(event.data for event in StateStore(directory / "state.json").events()
                          if event.event == "launch_intent")
            self.assertEqual(launch["eta_multiplier"], expected)
            self.assertEqual(launch["repo_key"], repo_key)

    def test_digest_run_timing_reasons_and_read_only(self):
        state = self.store.record(self.initial, "launch_intent", unit_id="first",
                                  data={"attempt_id": "a", "eta_seconds": 12})
        state = self.store.record(state, "worker_failure", unit_id="first",
                                  data={"attempt_id": "a", "elapsed_seconds": 3, "reason": "timeout"})
        self.store.record(replace(state, status="blocked"), "approval_closed", unit_id="second",
                          data={"reason": "denied"})
        approvals = Approvals(self.run_dir / "approvals.sqlite")
        approvals.request("one", scope="local", reason="consent", rule="R8", actor="worker")
        before = {p: p.read_bytes() for p in self.run_dir.iterdir() if p.is_file()}
        digest = format_digest(self.run_dir)
        self.assertIn("Status: blocked", digest)
        self.assertIn("Units: 2 total, 2 pending", digest)
        self.assertIn("Seconds: 12 estimated, 3 actual", digest)
        self.assertIn("Pending approvals: 1", digest)
        self.assertIn("Reason: timeout", digest)
        self.assertIn("Reason: denied", digest)
        self.assertEqual(before, {p: p.read_bytes() for p in self.run_dir.iterdir() if p.is_file()})
        with self.assertRaises(ValidationError):
            format_digest(self.run_dir, records_db=self.root / "missing.sqlite")
        self.assertFalse((self.root / "missing.sqlite").exists())

    def test_digest_backlog_incomplete_children(self):
        work = self.root / "backlog"
        work.mkdir()
        snapshot = {"status": "running", "total": 3, "passed": 0, "skipped": 0, "failed": 1,
                    "results": [{"run_id": "a", "status": "failed", "error": "apply broke"},
                                {"run_id": "b", "status": "not_run", "error": None},
                                {"run_id": "c", "status": "not_run", "error": None}]}
        (work / "backlog_state.json").write_text(json.dumps(snapshot))
        child = StateStore(work / "a" / "state.json")
        state = child.initialize(RunState("a", "goal", {"u": "pending"}))
        state = child.record(state, "launch_intent", unit_id="u", data={"attempt_id": "x", "eta_seconds": 5})
        child.record(state, "integration_blocked", unit_id="u", data={"reason": "conflict"})
        (work / "b").mkdir()
        Approvals(work / "b" / "approvals.sqlite").request(
            "one", scope="local", reason="consent", rule="R8", actor="worker")
        before = {p: p.read_bytes() for p in work.rglob("*") if p.is_file()}
        digest = format_digest(work)
        self.assertIn("Goals: 3 total, 0 passed, 0 skipped, 1 failed", digest)
        self.assertIn("Seconds: 5 estimated, unavailable actual", digest)
        self.assertIn("Pending approvals: 1", digest)
        self.assertIn("Reason: a: apply broke", digest)
        self.assertIn("Reason: a: conflict", digest)
        self.assertEqual(before, {p: p.read_bytes() for p in work.rglob("*") if p.is_file()})
        self.assertFalse((work / "c").exists())

    def test_digest_without_timing_and_missing_directory(self):
        digest = format_digest(self.run_dir)
        self.assertNotIn("Seconds:", digest)
        self.assertIn("Pending approvals: 0", digest)
        with self.assertRaisesRegex(FileNotFoundError, "directory does not exist"):
            format_digest(self.root / "missing")
        self.assertFalse((self.root / "missing").exists())

    def test_missing_run_returns_cli_error(self):
        missing = self.root / "missing"
        result = self.report(missing)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("agent-flow:", result.stderr)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
