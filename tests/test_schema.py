import unittest
from dataclasses import replace

from agent_flow.schema import (
    ContractSpec, DecisionPolicy, FileSlice, Goal, InferenceEntry, PlanManifest,
    RunState, TaskUnit, TelemetryRecord, ValidationError, WorkerSeed,
)

RULES = ("Use Python 3.11.", "Use the standard library.", "Run unit tests.")
STAMP = "2026-12-08T12:00:00+00:00"


def manifest():
    return PlanManifest(
        Goal("g1", "Build an example"),
        (TaskUnit("first", "Implement", ("service.py",),
                  read_files=(FileSlice("input.txt", 2, 3),),
                  contracts=(ContractSpec("service.py", ("Service.run",)),),
                  tags={"complexity": "low", "coupling": "low", "domain": "service"}),
         TaskUnit("second", "Verify", ("test_service.py",), depends_on=("first",))),
        RULES,
    )


class SchemaTests(unittest.TestCase):
    def test_unit_verify_cmd_wire_compatibility(self):
        legacy = manifest().to_dict()
        self.assertTrue(all("verify_cmd" not in unit for unit in legacy["units"]))
        loaded = PlanManifest.from_dict(legacy)
        self.assertIsNone(loaded.units[0].verify_cmd)
        self.assertEqual(loaded.to_dict(), legacy)

        legacy["units"][0]["verify_cmd"] = "python3 -m unittest"
        loaded = PlanManifest.from_dict(legacy)
        self.assertEqual(loaded.units[0].verify_cmd, "python3 -m unittest")
        self.assertEqual(loaded.to_dict(), legacy)
        self.assertEqual(PlanManifest.from_json(loaded.to_json()), loaded)
        self.assertEqual(TaskUnit.from_json(loaded.units[0].to_json()), loaded.units[0])

        for command in ("", "  \t", 1, True, [], {}):
            legacy["units"][0]["verify_cmd"] = command
            with self.subTest(command=command), self.assertRaises(ValidationError):
                PlanManifest.from_dict(legacy)
            with self.subTest(direct_command=command), self.assertRaises(ValidationError):
                TaskUnit("unit", "objective", (), verify_cmd=command)

    def test_allow_empty_wire_compatibility(self):
        legacy = manifest().to_dict()
        self.assertNotIn("allow_empty", legacy["units"][0])
        self.assertEqual(PlanManifest.from_dict(legacy).to_dict(), legacy)
        legacy["units"][0]["allow_empty"] = True
        self.assertTrue(PlanManifest.from_dict(legacy).units[0].allow_empty)
        self.assertEqual(PlanManifest.from_dict(legacy).to_dict(), legacy)
        legacy["units"][0]["allow_empty"] = False
        self.assertNotIn("allow_empty", PlanManifest.from_dict(legacy).to_dict()["units"][0])
        legacy["units"][0]["allow_empty"] = 1
        with self.assertRaises(ValidationError):
            PlanManifest.from_dict(legacy)

    def test_all_public_schemas_round_trip(self):
        plan = manifest()
        state = replace(RunState.for_manifest("r1", plan), event_sequence=1)
        values = (
            plan.goal, plan, plan.units[0], plan.units[0].contracts[0], plan.units[0].read_files[0],
            WorkerSeed("model", "low", ("standard",), 103, 5), state,
            TelemetryRecord("r1", 1, STAMP, "dispatch", "first",
                            {"reused": False, "attempt": 1, "note": None}, state),
            InferenceEntry("i1", "Example claim", ("r1/1",), STAMP, 0.5),
            DecisionPolicy("fast"),
        )
        for value in values:
            with self.subTest(type=type(value).__name__):
                self.assertEqual(type(value).from_json(value.to_json()), value)
                self.assertEqual(type(value).from_dict(value.to_dict()), value)

    def test_strict_wire_validation(self):
        invalid = (
            '{"goal_id":"g","objective":"x","extra":1}',
            '{"goal_id":"g","objective":"x","objective":"y"}',
            '{"goal_id":"g","objective":"x","tradeoff":"quick"}',
            '{"goal_id":"g","objective":NaN}',
            '{"goal_id":"g","objective":"  "}',
            '{"goal_id":"g","objective":"x","acceptance_criteria":"done"}',
            '{"goal_id":"g","objective":"x","acceptance_criteria":null}',
            '{"objective":"x"}',
        )
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                Goal.from_json(payload)
        for version in (True, 2, "1"):
            data = manifest().to_dict()
            data["schema_version"] = version
            with self.subTest(version=version), self.assertRaises(ValidationError):
                PlanManifest.from_dict(data)
        with self.assertRaises(ValidationError):
            Goal("g", "x", source="structured")
        with self.assertRaises(ValidationError):
            DecisionPolicy("balanced", worker_count=True)
        with self.assertRaises(ValidationError):
            DecisionPolicy("balanced", eta_multiplier=float("inf"))

    def test_unit_integration_wave_manifest_serialization(self):
        legacy = manifest().to_dict()
        self.assertTrue(all("integration_wave" not in unit for unit in legacy["units"]))
        loaded = PlanManifest.from_dict(legacy)
        self.assertIsNone(loaded.units[0].integration_wave)
        self.assertEqual(loaded.to_dict(), legacy)
        self.assertEqual(PlanManifest.from_json(loaded.to_json()).to_dict(), legacy)

        for priority in (0, 3, None):
            data = manifest().to_dict()
            data["units"][0]["integration_wave"] = priority
            with self.subTest(priority=priority):
                loaded = PlanManifest.from_dict(data)
                self.assertEqual(loaded.units[0].integration_wave, priority)
                if priority is None:
                    del data["units"][0]["integration_wave"]
                self.assertEqual(loaded.to_dict(), data)
                self.assertEqual(PlanManifest.from_json(loaded.to_json()), loaded)

        for priority in (-1, True, 1.5, "1", [], {}):
            data = manifest().to_dict()
            data["units"][0]["integration_wave"] = priority
            with self.subTest(invalid_priority=priority), self.assertRaises(ValidationError):
                PlanManifest.from_dict(data)
        self.assertEqual(DecisionPolicy("balanced").to_dict()["integration_wave"], False)
        self.assertTrue(DecisionPolicy.from_dict({"tradeoff": "balanced",
                                                  "integration_wave": True}).integration_wave)

    def test_paths_slices_contracts_and_tags(self):
        for path in ("/abs", "../escape", "x/../file", "x//file", "./file", ".", "C:/x",
                     "x\\y", ".git/config", ".steward/x"):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                FileSlice(path)
        for construct in (
            lambda: FileSlice("file", 0), lambda: FileSlice("file", 4, 1),
            lambda: ContractSpec("readme.md"), lambda: ContractSpec("main.py", ("A.b.c",)),
            lambda: ContractSpec("main.py", ("class",)),
            lambda: TaskUnit("unit", "x", ("file", "file")),
            lambda: TaskUnit("unit", "x", (), tags={"domain": "trees"}),
        ):
            with self.assertRaises(ValidationError):
                construct()

    def test_dependency_and_candidate_invariants(self):
        plan = manifest()
        a, b = plan.units
        for units, mode in (
            ((a, a), "merge_all"),
            ((replace(a, depends_on=("alien",)), b), "merge_all"),
            ((replace(a, depends_on=(b.unit_id,)), b), "merge_all"),
            ((a, b), "pick_best"),
            ((a,), "pick_best"),
            ((), "merge_all"),
        ):
            with self.subTest(units=units, mode=mode), self.assertRaises(ValidationError):
                PlanManifest(plan.goal, units, RULES, mode)
        self.assertEqual(PlanManifest(plan.goal, (a, replace(b, depends_on=())), RULES,
                                      "pick_best").mode, "pick_best")
        with self.assertRaises(ValidationError):
            replace(plan, active_rules=("one", "two"))

    def test_state_and_record_invariants(self):
        with self.assertRaises(ValidationError):
            RunState("r", "g", {"worker": "invented"})
        with self.assertRaises(ValidationError):
            RunState("r", "g", {}, event_sequence=-1)
        with self.assertRaises(ValidationError):
            TelemetryRecord("r", 0, STAMP, "dispatch")
        with self.assertRaises(ValidationError):
            TelemetryRecord("r", 1, "2026-12-08", "dispatch")
        with self.assertRaises(ValidationError):
            TelemetryRecord("r", 1, STAMP, "x", state_after=RunState("other", "g", {}, event_sequence=1))
        with self.assertRaises(ValidationError):
            InferenceEntry("i", "claim", (), STAMP, 0.8)
        with self.assertRaises(ValidationError):
            InferenceEntry("i", "claim", ("r/1",), STAMP, 1.1)

    def test_decision_deadline(self):
        self.assertEqual(DecisionPolicy("balanced").deadline_seconds(100), 180)
        for value in (0, -1, True, float("nan")):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                DecisionPolicy("balanced").deadline_seconds(value)
