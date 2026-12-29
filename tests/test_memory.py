"""T4 MEM-01〜04 tests. All data is fictional."""
import json
import tempfile
import unittest
from pathlib import Path

from agent_large.memory import (FourTierMemory, JudgmentLearner,
                                RecommendationRejected, FailureExplorer,
                                classify_cause, Finding, generate_bundle,
                                ImmutableViolation, StaleEpoch, DuplicateRecord)


class TestFourTierMemory(unittest.TestCase):
    def setUp(self):
        self.m = FourTierMemory()

    def test_episodic_append_and_pointer(self):
        p = self.m.append_episode("fictional alpha episode", source="test",
                                  record_id="ep1")
        self.assertEqual(p.layer, "episodic")
        self.assertTrue(str(p).endswith("#ep1"))
        self.assertEqual(self.m.get_episode("ep1").text, "fictional alpha episode")

    def test_episodic_immutable_and_duplicate_refused(self):
        self.m.append_episode("one", record_id="ep1")
        with self.assertRaises(DuplicateRecord):
            self.m.append_episode("again", record_id="ep1")
        with self.assertRaises(ImmutableViolation):
            self.m.update_episode("ep1", "changed")
        with self.assertRaises(ImmutableViolation):
            self.m.delete_episode("ep1")
        with self.assertRaises(Exception):
            self.m.append_episode("   ")

    def test_episodic_hash_chain_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as d:
            m = FourTierMemory(d)
            m.append_episode("first fictional", record_id="a")
            m.append_episode("second fictional", record_id="b")
            self.assertTrue(m.verify_episodic_chain())
            # reload clean
            self.assertTrue(FourTierMemory(d).verify_episodic_chain())
            # tamper with the raw log -> load must refuse
            f = Path(d) / "episodic.jsonl"
            lines = f.read_text().splitlines()
            row = json.loads(lines[0]); row["text"] = "tampered"
            lines[0] = json.dumps(row)
            f.write_text("\n".join(lines) + "\n")
            with self.assertRaises(ImmutableViolation):
                FourTierMemory(d)

    def test_canonical_single_source_and_stale_epoch_refused(self):
        self.m.set_canonical("fictional_counter", 1, epoch=1)
        self.m.set_canonical("fictional_counter", 2, epoch=2)
        self.assertEqual(self.m.get_canonical("fictional_counter"), 2)
        with self.assertRaises(StaleEpoch):
            self.m.set_canonical("fictional_counter", 99, epoch=2)
        with self.assertRaises(StaleEpoch):
            self.m.set_canonical("fictional_counter", 99, epoch=1)
        self.assertEqual(self.m.get_canonical("fictional_counter"), 2)

    def test_semantic_requires_evidence_and_supersede_keeps_history(self):
        with self.assertRaises(Exception):
            self.m.add_semantic("preference", "likes fictional tea")
        p1 = self.m.add_semantic("preference", "likes fictional tea",
                                 evidence_ids=["ep1"], node_id="n1")
        p2 = self.m.supersede_semantic("n1", "preference",
                                       "likes fictional coffee",
                                       evidence_ids=["ep2"])
        active = self.m.semantic_nodes()
        self.assertEqual([n.statement for n in active],
                         ["likes fictional coffee"])
        all_nodes = self.m.semantic_nodes(active_only=False)
        self.assertEqual(len(all_nodes), 2)
        old = [n for n in all_nodes if n.node_id == "n1"][0]
        self.assertEqual(old.status, "superseded")
        self.assertEqual(old.superseded_by, p2.record_id)

    def test_procedural_pointer_only_and_resolve(self):
        p = self.m.add_procedural("R-EXAMPLE", "/fictional/RULES.md",
                                  trigger="before fictional reply",
                                  title="example rule")
        self.assertEqual(str(p), "/fictional/RULES.md#R-EXAMPLE")
        with self.assertRaises(Exception):
            self.m.add_procedural("R-BAD", "/x.md", "t", body="rule text here")
        body = self.m.resolve_procedural(
            "R-EXAMPLE", reader=lambda path, rid: f"body of {rid} from {path}")
        self.assertIn("R-EXAMPLE", body)

    def test_search_across_layers_and_context_pack_pointers(self):
        self.m.append_episode("fictional zebra migration notes", record_id="ep9")
        self.m.set_canonical("zebra_count", 7, epoch=1)
        self.m.add_semantic("context", "zebra project is fictional",
                            evidence_ids=["ep9"], node_id="nz")
        self.m.add_procedural("R-ZEBRA", "/fictional/RULES.md",
                              trigger="zebra handling", title="zebra")
        hits = self.m.search("zebra")
        self.assertEqual({h.pointer.layer for h in hits},
                         {"episodic", "canonical", "semantic", "procedural"})
        pack = self.m.context_pack("zebra")
        self.assertTrue(all("path" in r and "id" in r for r in pack))
        self.assertEqual(self.m.search(""), [])
        self.assertEqual(self.m.search("nonexistenttoken"), [])

    def test_persistence_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            m = FourTierMemory(d)
            m.append_episode("persisted fictional", record_id="e1")
            m.set_canonical("k", "v", epoch=3)
            m.add_semantic("preference", "fictional pref",
                           evidence_ids=["e1"], node_id="s1")
            m.add_procedural("R-P", "/fictional/R.md", "trig")
            m2 = FourTierMemory(d)
            self.assertEqual(m2.get_canonical("k"), "v")
            self.assertEqual(len(m2.semantic_nodes()), 1)
            self.assertTrue(m2.search("persisted"))
            self.assertTrue(m2.search("trig", layers=("procedural",)))


class TestJudgmentLearner(unittest.TestCase):
    def setUp(self):
        self.j = JudgmentLearner()
        for i in range(3):
            self.j.record_decision("scope", "large", rejected=("small",),
                                   evidence_id=f"ep{i}")
        self.j.record_decision("scope", "small", rejected=("large",),
                               evidence_id="epX")

    def test_profile_confidence_and_evidence(self):
        rows = {r["value"]: r for r in self.j.profile("scope")}
        self.assertGreater(rows["large"]["confidence"],
                           rows["small"]["confidence"])
        self.assertEqual(rows["large"]["wins"], 3)
        self.assertIn("ep0", rows["large"]["evidence_ids"])
        self.assertEqual(self.j.preferred("scope").value, "large")

    def test_recommendation_without_counter_argument_refused(self):
        with self.assertRaises(RecommendationRejected):
            self.j.recommend("scope", ["large", "small"], counter_arguments=[])
        with self.assertRaises(RecommendationRejected):
            self.j.recommend("scope", ["large", "small"], counter_arguments=["  "])
        with self.assertRaises(RecommendationRejected):
            self.j.recommend("scope", ["large"], counter_arguments=["risk"])

    def test_recommendation_with_counter_argument(self):
        rec = self.j.recommend(
            "scope", ["large", "small"],
            counter_arguments=["large scope costs more fictional tokens"])
        self.assertEqual(rec.recommended, "large")
        self.assertTrue(rec.aligned_with_preference)
        self.assertTrue(rec.counter_arguments)
        self.assertTrue(rec.supporting_evidence_ids)

    def test_sycophancy_metrics(self):
        self.j.recommend("scope", ["large", "small"],
                         counter_arguments=["cost risk"])
        m = self.j.sycophancy_metrics()
        self.assertEqual(m["with_counter_argument_ratio"], 1.0)
        self.assertEqual(m["aligned_with_preference_ratio"], 1.0)

    def test_invalid_decision_refused(self):
        with self.assertRaises(ValueError):
            self.j.record_decision("scope", "large", rejected=("large",))


class TestFailureExplorer(unittest.TestCase):
    def test_classify_cause(self):
        self.assertEqual(classify_cause("HTTP 429 rate limit"), "limit")
        self.assertEqual(classify_cause("schema parse error: missing field"), "data")
        self.assertEqual(classify_cause("connection timeout"), "environment")
        self.assertEqual(classify_cause("syntax崩れ in long patch"), "model_limit")
        self.assertEqual(classify_cause("hypothesis mismatch"), "hypothesis")
        self.assertEqual(classify_cause("something odd"), "unknown")
        self.assertEqual(classify_cause("anything", explicit="data"), "data")
        with self.assertRaises(ValueError):
            classify_cause("x", explicit="bogus")

    def test_three_same_cause_escalates(self):
        fx = FailureExplorer()
        for _ in range(2):
            fx.record_failure("comp-a", "429 quota")
        self.assertFalse(fx.escalation("comp-a", "limit")["escalated"])
        fx.record_failure("comp-a", "429 quota again")
        esc = fx.escalation("comp-a", "limit")
        self.assertTrue(esc["escalated"])
        self.assertEqual(esc["count"], 3)
        self.assertNotEqual(esc["assignee_tier"], "standard")
        # different component unaffected
        self.assertFalse(fx.escalation("comp-b", "limit")["escalated"])

    def test_isolation_experiment_one_factor(self):
        fx = FailureExplorer()
        f = fx.record_failure("comp-a", "connection timeout",
                              method="method-x", task_type="patch")
        exp = fx.isolation_experiment(f, depends_on=["task-0"])
        self.assertEqual(exp.cause_key, "environment")
        self.assertTrue(exp.vary_one_factor)
        self.assertIn("code version", exp.hold_constant)
        self.assertTrue(exp.discriminating_outcome)
        self.assertEqual(exp.depends_on, ("task-0",))

    def test_capability_map(self):
        fx = FailureExplorer()
        fx.record_success("method-x", "patch")
        fx.record_success("method-x", "patch")
        fx.record_failure("c", "429", method="method-x", task_type="patch")
        rows = fx.capability_map()
        self.assertEqual(rows[0]["success_rate"], round(2 / 3, 4))


class TestSelfImprovement(unittest.TestCase):
    def _finding(self, **kw):
        base = dict(rule_id="R-EXAMPLE", summary="never emit fictional token",
                    example="reply contains FORBIDDEN_TOKEN here",
                    slipped_because="no machine check existed",
                    trigger="before every fictional reply",
                    check_name="forbidden_token",
                    forbidden_pattern=r"FORBIDDEN_TOKEN",
                    evidence_ids=("ep1",))
        base.update(kw)
        return Finding(**base)

    def test_bundle_three_point_set_and_firing_test(self):
        b = generate_bundle(self._finding())
        self.assertIn("R-EXAMPLE", b.canonical_patch)
        self.assertIn("before every fictional reply", b.trigger_definition)
        self.assertIn("def check_forbidden_token", b.execution_patch)
        self.assertIn("test_fires_on_known_bad_example", b.firing_test)
        self.assertEqual(b.validate(), [])
        # generated check actually fires / stays silent
        ns = {}
        exec(b.execution_patch, ns)
        self.assertTrue(ns["check_forbidden_token"]("x FORBIDDEN_TOKEN y"))
        self.assertFalse(ns["check_forbidden_token"]("clean"))

    def test_never_auto_applies(self):
        b = generate_bundle(self._finding())
        self.assertFalse(b.auto_applied)
        self.assertTrue(b.requires_approval)
        self.assertEqual(b.status, "proposed")
        with self.assertRaises(PermissionError):
            b.apply()

    def test_pattern_must_match_example_and_be_valid(self):
        with self.assertRaises(ValueError):
            generate_bundle(self._finding(forbidden_pattern=r"NEVER_MATCHES"))
        with self.assertRaises(ValueError):
            generate_bundle(self._finding(forbidden_pattern=r"([invalid"))
        with self.assertRaises(ValueError):
            generate_bundle(self._finding(summary=""))


if __name__ == "__main__":
    unittest.main()
