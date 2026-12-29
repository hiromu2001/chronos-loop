"""INIT-00契約v2 + INIT-13統合基盤のテスト (レビュー判定 §5, §7, §11)。

実行: cd ~/agent-workspace && python3 -m unittest tests.test_integration_contracts -v
"""
import importlib.util
import json
import os
import unittest

from agent_large.contracts import generate_v2
from agent_large.contracts.input_version import (
    InputVersionError, LegacyVersionMap, input_version, legacy_input_version,
    normalize_input, spec_hash, split_execution_info)
from agent_large.contracts.transitions import (
    EFFECT_STATES, EFFECT_TRANSITIONS, STEP_STATES, STEP_TRANSITIONS,
    UnknownStateError, allowed_targets, can_transition, transition_counts)
from agent_large.integration import (
    check_changed_paths, check_component_ownership, load_manifest, path_owner,
    run_integration_checks)

V2_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                      "agent_large", "contracts", "v2")
V2_DIR = os.path.normpath(V2_DIR)


def load_json(*parts):
    with open(os.path.join(V2_DIR, *parts), encoding="utf-8") as fh:
        return json.load(fh)


def load_mock(component):
    path = os.path.join(V2_DIR, "components", component, "mock.py")
    spec = importlib.util.spec_from_file_location(f"mock_{component}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ManifestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = load_manifest(V2_DIR)

    def test_28_components_no_duplicates_no_missing(self):
        components = self.manifest["components"]
        self.assertEqual(len(components), 28)
        self.assertEqual(len(set(components)), 28)
        assigned = [c for comps in self.manifest["owners"].values() for c in comps]
        self.assertEqual(len(assigned), 28)
        self.assertEqual(sorted(assigned), sorted(components))
        self.assertEqual(check_component_ownership(self.manifest), [])

    def test_7_domains(self):
        self.assertEqual(self.manifest["domains"],
                         ["research", "study", "routine", "schedule", "dev",
                          "hobby", "career"])

    def test_tier1_section_5_2_keys(self):
        m = self.manifest
        self.assertEqual(m["version"], 2)
        self.assertEqual(m["run_key"],
                         ["domain", "task_id", "step", "input_version"])
        self.assertEqual(m["effect_key"],
                         ["scope", "target", "operation", "occurrence_id"])
        self.assertEqual(m["fence"],
                         ["lineage", "task_epoch", "resource_epoch",
                          "owner_id", "revision", "stop_generation"])
        self.assertEqual(m["evidence"],
                         ["run_id", "attempt_no", "input_version", "spec_hash",
                          "kind", "artifact_ref", "sha256", "bytes",
                          "verifier_version", "verdict"])
        self.assertEqual(m["allow"],
                         ["local_compute", "isolated_write", "local_verify",
                          "local_render", "offline_replay"])
        self.assertEqual(m["max_attempts_per_cause"], 3)
        self.assertEqual(m["max_depth"], 6)
        self.assertIs(m["external_send"], False)
        self.assertIs(m["production_activation"], False)

    def test_manifest_yaml_matches_json_components(self):
        with open(os.path.join(V2_DIR, "manifest.yaml"), encoding="utf-8") as fh:
            yaml_text = fh.read()
        for component in self.manifest["components"]:
            self.assertIn(component, yaml_text)
        for domain in self.manifest["domains"]:
            self.assertIn(domain, yaml_text)
        self.assertIn("max_attempts_per_cause: 3", yaml_text)
        self.assertIn("external_send: false", yaml_text)

    def test_ownership_check_detects_duplicate_and_missing(self):
        broken = json.loads(json.dumps(self.manifest))
        broken["owners"]["01"] = ["KRN-01", "KRN-01"]
        broken["owners"]["16"] = []
        problems = check_component_ownership(broken)
        self.assertTrue(any("more than once" in p for p in problems))
        self.assertTrue(any("not assigned" in p and "DOM-01" in p
                            for p in problems))


class ComponentContractsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = load_manifest(V2_DIR)

    def test_all_contract_files_exist(self):
        files = self.manifest["component_contract_files"]
        self.assertEqual(len(files), 7)
        count = 0
        for component in self.manifest["components"]:
            for filename in files:
                path = os.path.join(V2_DIR, "components", component, filename)
                self.assertTrue(os.path.isfile(path), path)
                count += 1
        self.assertEqual(count, 28 * 7)

    def test_mock_valid_matches_expected_and_invalid_rejected(self):
        for component in self.manifest["components"]:
            with self.subTest(component=component):
                mock = load_mock(component)
                valid = load_json("components", component, "valid.json")
                invalid = load_json("components", component, "invalid.json")
                expected = load_json("components", component, "expected.json")
                self.assertEqual(mock.run(valid), expected)
                with self.assertRaises(ValueError):
                    mock.run(invalid)

    def test_schemas_cover_valid_and_expected_fields(self):
        for component in self.manifest["components"]:
            with self.subTest(component=component):
                in_schema = load_json("components", component,
                                      "input.schema.json")
                out_schema = load_json("components", component,
                                       "output.schema.json")
                valid = load_json("components", component, "valid.json")
                expected = load_json("components", component, "expected.json")
                self.assertEqual(sorted(in_schema["required"]), sorted(valid))
                self.assertEqual(sorted(out_schema["required"]),
                                 sorted(expected["outputs"]))
                errors = load_json("components", component, "errors.json")
                codes = {e["code"] for e in errors["errors"]}
                self.assertIn("invalid_input", codes)
                self.assertIn("unknown_outcome", codes)
                for error in errors["errors"]:
                    self.assertIn("retryable", error)

    def test_generated_files_have_no_drift(self):
        artifacts = generate_v2.build_artifacts()
        self.assertEqual(len(artifacts), 28 * 7 + 3)
        for relpath, expected in artifacts.items():
            with open(os.path.join(V2_DIR, relpath), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), expected, relpath)


class InputVersionTest(unittest.TestCase):
    def test_same_input_same_sha_regardless_of_key_order(self):
        a = {"domain": "dev", "nested": {"x": 1, "y": [1, 2]}, "task_id": "t1"}
        b = {"task_id": "t1", "nested": {"y": [1, 2], "x": 1}, "domain": "dev"}
        self.assertEqual(input_version(a), input_version(b))
        self.assertEqual(len(input_version(a)), 64)

    def test_different_input_different_sha(self):
        self.assertNotEqual(input_version({"value": 1}),
                            input_version({"value": 2}))

    def test_execution_info_separated_at_any_depth(self):
        base = {"task_id": "t1", "params": {"threshold": 3}}
        with_exec = {"task_id": "t1", "owner_id": "worker-a",
                     "notified_at": "2030-01-01T00:00:00Z",
                     "params": {"threshold": 3, "retry_count": 2,
                                "attempt_no": 5}}
        self.assertEqual(input_version(base), input_version(with_exec))
        semantic, execution = split_execution_info(with_exec)
        self.assertEqual(semantic, normalize_input(base))
        self.assertEqual(execution["$.owner_id"], "worker-a")
        self.assertEqual(execution["$.params.retry_count"], 2)
        self.assertEqual(execution["$.params.attempt_no"], 5)
        self.assertIn("$.notified_at", execution)

    def test_nested_normalization(self):
        self.assertEqual(normalize_input({"a": (1, 2), "b": {3, 1, 2}}),
                         {"a": [1, 2], "b": [1, 2, 3]})
        self.assertEqual(input_version({"v": -0.0}), input_version({"v": 0.0}))

    def test_spec_hash_separate_from_input_version(self):
        payload = {"task_id": "t1", "value": 1}
        before = input_version(payload)
        self.assertNotEqual(spec_hash(payload), before)
        # 仕様変更は spec_hash だけを変え、入力版を変えない
        self.assertNotEqual(spec_hash({"rule": "a"}), spec_hash({"rule": "b"}))
        self.assertEqual(input_version(payload), before)

    def test_legacy_map_roundtrip(self):
        payload = {"task_id": "t1", "owner_id": "worker-a", "value": 1}
        legacy = LegacyVersionMap()
        old, new = legacy.register(payload)
        self.assertEqual(old, legacy_input_version(payload))
        self.assertEqual(new, input_version(payload))
        self.assertNotEqual(old, new)  # 旧版は実行情報を含むため別ハッシュ
        restored = LegacyVersionMap.from_dict(legacy.to_dict())
        self.assertEqual(restored.resolve(old), new)
        self.assertIsNone(restored.resolve("f" * 64))
        self.assertEqual(len(restored), 1)

    def test_invalid_inputs_rejected(self):
        with self.assertRaises(InputVersionError):
            input_version({1: "non-string key"})
        with self.assertRaises(InputVersionError):
            input_version({"v": float("nan")})
        with self.assertRaises(InputVersionError):
            input_version({"v": object()})


class TransitionTableTest(unittest.TestCase):
    def test_step_table_121_pairs_27_allowed(self):
        pairs = [(f, t) for f in STEP_STATES for t in STEP_STATES]
        self.assertEqual(len(pairs), 121)
        allowed = [p for p in pairs if STEP_TRANSITIONS[p[0]][p[1]]]
        self.assertEqual(len(allowed), 27)
        for from_state, to_state in pairs:
            self.assertEqual(can_transition("step", from_state, to_state),
                             STEP_TRANSITIONS[from_state][to_state])

    def test_effect_table_25_pairs_7_allowed(self):
        pairs = [(f, t) for f in EFFECT_STATES for t in EFFECT_STATES]
        self.assertEqual(len(pairs), 25)
        allowed = [p for p in pairs if EFFECT_TRANSITIONS[p[0]][p[1]]]
        self.assertEqual(len(allowed), 7)
        for from_state, to_state in pairs:
            self.assertEqual(can_transition("effect", from_state, to_state),
                             EFFECT_TRANSITIONS[from_state][to_state])

    def test_counts_and_key_rules(self):
        self.assertEqual(transition_counts(), (121, 27, 25, 7))
        # 成否不明から実行状態への直接遷移は禁止、照合を経る
        self.assertFalse(can_transition("step", "unknown", "executing"))
        self.assertTrue(can_transition("step", "unknown", "reconciling"))
        self.assertEqual(allowed_targets("step", "applied"), [])
        self.assertEqual(allowed_targets("effect", "confirmed"), [])
        self.assertEqual(allowed_targets("effect", "failed"), [])

    def test_transitions_json_matches_module(self):
        data = load_json("transitions.json")
        self.assertEqual(data["step_states"], list(STEP_STATES))
        self.assertEqual(data["effect_states"], list(EFFECT_STATES))
        self.assertEqual(data["step_transitions"], STEP_TRANSITIONS)
        self.assertEqual(data["effect_transitions"], EFFECT_TRANSITIONS)

    def test_unknown_state_rejected(self):
        with self.assertRaises(UnknownStateError):
            can_transition("step", "planned", "no-such-state")
        with self.assertRaises(UnknownStateError):
            can_transition("no-such-kind", "planned", "claimed")


class OwnershipCheckTest(unittest.TestCase):
    def test_own_paths_pass(self):
        self.assertEqual(
            check_changed_paths("13", [
                "agent_large/integration/ownership.py",
                "tests/agent_large/test_integration_contracts.py"]), [])
        self.assertEqual(
            check_changed_paths("00", [
                "agent_large/contracts/v2/manifest.yaml",
                "agent_large/contracts/input_version.py"]), [])

    def test_foreign_paths_detected(self):
        violations = check_changed_paths("13", [
            "agent_large/integration/checks.py",
            "agent_large/kernel/ledger.py",
            "agent_large/contracts/types.py",
            "somewhere/else.py"])
        self.assertEqual(len(violations), 3)
        owners = {v["path"]: v["owner"] for v in violations}
        self.assertEqual(owners["agent_large/kernel/ledger.py"], "01")
        self.assertEqual(owners["agent_large/contracts/types.py"], "00")
        self.assertIsNone(owners["somewhere/else.py"])

    def test_path_owner_longest_prefix(self):
        self.assertEqual(path_owner("agent_large/kernel/runner.py"), "02")
        self.assertEqual(path_owner("agent_large/observe/poller.py"), "04")
        self.assertEqual(path_owner("agent_large/observe/nocturnal.py"), "06")
        self.assertIsNone(path_owner("README.md"))

    def test_unknown_track_rejected(self):
        violations = check_changed_paths("99", ["agent_large/ui/render.py"])
        self.assertEqual(len(violations), 1)
        self.assertIn("unknown track", violations[0]["reason"])


class IntegrationChecksTest(unittest.TestCase):
    def test_run_integration_checks_clean(self):
        self.assertEqual(run_integration_checks(V2_DIR), [])


if __name__ == "__main__":
    unittest.main()
