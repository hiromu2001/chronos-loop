"""DOM-01 7分野アダプタ試験。実データ・固有名詞は使わず汎用値のみ。"""
import math
import unittest

from agent_large.contracts.types import GATE_ALLOW, GATE_DENY, GATE_HOLD
from agent_large.domains import (
    DOMAIN_IDS,
    all_adapters,
    backlog_priority,
    deadline_plan,
    floor_guard,
    free_slots,
    get_adapter,
    goal_gap,
    progress_drift,
    total_cost,
)

TS = 1_700_000_000.0
DAY = 86400.0


def actions(proposals):
    return [p.action for p in proposals]


class TestRegistryAndCommon(unittest.TestCase):
    def test_seven_domains_registered(self):
        self.assertEqual(
            set(DOMAIN_IDS),
            {"research", "study", "routine", "schedule", "dev", "hobby", "career"})
        self.assertEqual(len(DOMAIN_IDS), 7)

    def test_unknown_domain_rejected(self):
        with self.assertRaises(ValueError):
            get_adapter("nope")

    def test_all_adapters_with_config_injection(self):
        adapters = all_adapters({"routine": {"amount_floor": 100.0}})
        self.assertEqual(set(adapters), set(DOMAIN_IDS))
        self.assertEqual(adapters["routine"].config["amount_floor"], 100.0)

    def test_config_is_copied(self):
        cfg = {"amount_floor": 100.0}
        adapter = get_adapter("routine", cfg)
        cfg["amount_floor"] = 1.0
        self.assertEqual(adapter.config["amount_floor"], 100.0)

    def test_normalize_requires_ts(self):
        with self.assertRaises(ValueError):
            get_adapter("study").normalize({"planned_units": 1})

    def test_normalize_rejects_non_finite_and_bool(self):
        a = get_adapter("study")
        for bad in (math.inf, math.nan, True, "3"):
            with self.assertRaises(ValueError):
                a.normalize({"ts": TS, "planned_units": bad})

    def test_normalize_rejects_forbidden_keys_recursively(self):
        a = get_adapter("research")
        with self.assertRaises(ValueError):
            a.normalize({"ts": TS, "nested": {"restricted" + "_data": [1]}})
        with self.assertRaises(ValueError):
            a.normalize({"ts": TS, "data_classification": "sensitive_row"})

    def test_gate_crossing_and_dlp(self):
        a = get_adapter("hobby")
        self.assertEqual(a.gate_for("keep_watching").decision, GATE_ALLOW)
        for action in ("purchase", "publish", "delete", "external_send", "billing"):
            self.assertEqual(a.gate_for(action).decision, GATE_HOLD, action)
        self.assertEqual(
            a.gate_for("keep_watching", {"api_key": "x"}).decision, GATE_DENY)
        self.assertEqual(
            a.gate_for("keep_watching",
                       {"data_classification": "individual_prediction"}).decision,
            GATE_DENY)

    def test_evidence_round_trip_and_tamper(self):
        a = get_adapter("study")
        obs = a.normalize({"ts": TS, "planned_units": 10, "completed_units": 5})
        proposal = a.propose(obs)[0]
        ev = a.evidence_for(proposal, {"done_units": 2})
        self.assertTrue(ev.verified)
        self.assertEqual(len(ev.sha256), 64)
        self.assertTrue(a.verify_evidence(ev, proposal, {"done_units": 2}))
        self.assertFalse(a.verify_evidence(ev, proposal, {"done_units": 3}))

    def test_proposals_sorted_by_priority_and_dedupe_stable(self):
        a = get_adapter("routine", {"amount_floor": 100.0, "secondary_target": 50.0})
        obs = a.normalize({"ts": TS, "amount": 80, "secondary": 20,
                           "days_since_record": 2})
        props = a.propose(obs)
        priorities = [p.priority for p in props]
        self.assertEqual(priorities, sorted(priorities, reverse=True))
        again = a.propose(obs)
        self.assertEqual([p.dedupe_key for p in props],
                         [p.dedupe_key for p in again])

    def test_domain_mismatch_rejected(self):
        study = get_adapter("study")
        obs = get_adapter("routine").normalize({"ts": TS, "amount": 10})
        with self.assertRaises(ValueError):
            study.propose(obs)
        self.assertTrue(study.check_invariants(obs))


class TestPureHelpers(unittest.TestCase):
    def test_deadline_plan(self):
        plan = deadline_plan(TS, TS + 10 * DAY, 20, capacity_per_day=1)
        self.assertEqual(plan["days_left"], 10.0)
        self.assertEqual(plan["required_per_day"], 2.0)
        self.assertFalse(plan["feasible"])
        self.assertGreaterEqual(plan["urgency"], 85.0)
        done = deadline_plan(TS, TS - DAY, 0)
        self.assertEqual(done["urgency"], 0.0)
        self.assertTrue(deadline_plan(TS, TS - DAY, 1)["overdue"])
        with self.assertRaises(ValueError):
            deadline_plan(TS, TS + DAY, -1)

    def test_progress_drift(self):
        self.assertEqual(progress_drift(10, 8)["status"], "behind")
        self.assertEqual(progress_drift(10, 10)["status"], "on_track")
        self.assertEqual(progress_drift(10, 12)["status"], "ahead")
        self.assertIsNone(progress_drift(0, 0)["ratio"])

    def test_floor_guard(self):
        g = floor_guard(80, floor=100, ceiling=200)
        self.assertTrue(g["below_floor"])
        self.assertEqual(g["guarded"], 100)
        self.assertEqual(g["shortfall"], 20)
        with self.assertRaises(ValueError):
            floor_guard(1, floor=10, ceiling=5)

    def test_free_slots_merges_and_clips(self):
        slots = free_slots([[10, 20], [15, 25], [90, 200]], [0, 100])
        self.assertEqual(slots, [(0.0, 10.0), (25.0, 90.0)])
        self.assertEqual(free_slots([], [0, 3600], min_minutes=61), [])
        with self.assertRaises(ValueError):
            free_slots([[5, 1]], [0, 10])

    def test_backlog_priority_ordering(self):
        high = backlog_priority(impact=9, effort=1, urgency=9, risk=1)
        low = backlog_priority(impact=2, effort=50, urgency=0, risk=9)
        self.assertGreater(high, low)
        self.assertTrue(0 <= low <= high <= 100)
        with self.assertRaises(ValueError):
            backlog_priority(impact=11, effort=1)

    def test_total_cost_includes_all_fees(self):
        self.assertEqual(total_cost(100, [10, 5, 1]), 116.0)
        with self.assertRaises(ValueError):
            total_cost(100, [-1])

    def test_goal_gap_factored_order(self):
        rows = goal_gap({"a": 1, "b": 0}, {"a": 3, "b": 2}, {"b": 2.0})
        self.assertEqual([r["key"] for r in rows], ["b", "a"])
        self.assertEqual(rows[0]["gap"], 2.0)


class TestResearch(unittest.TestCase):
    def setUp(self):
        self.a = get_adapter("research", {"target_rank_fraction": 0.1,
                                        "score_min": 0.0, "score_max": 1.0})

    def test_outside_target_band_proposes_experiment(self):
        obs = self.a.normalize({"ts": TS, "score": 0.5, "rank": 500,
                                "total_teams": 1000, "deadline_ts": TS + 5 * DAY,
                                "experiments_planned": 4, "experiments_done": 1})
        self.assertIn("run_experiment", actions(self.a.propose(obs)))
        self.assertAlmostEqual(obs.fields["rank_fraction"], 0.5)

    def test_verified_candidate_submit_is_gated(self):
        obs = self.a.normalize({"ts": TS, "rank": 50, "total_teams": 1000,
                                "candidate_verified": True,
                                "remaining_submissions": 2})
        props = self.a.propose(obs)
        submit = [p for p in props if p.action == "submit"]
        self.assertEqual(len(submit), 1)
        self.assertEqual(submit[0].gate.decision, GATE_HOLD)
        self.assertTrue(submit[0].requires_gate)

    def test_unverified_candidate_never_submits(self):
        obs = self.a.normalize({"ts": TS, "candidate_verified": False})
        self.assertNotIn("submit", actions(self.a.propose(obs)))
        self.assertIn("verify_candidate", actions(self.a.propose(obs)))

    def test_no_remaining_submissions_blocks_submit(self):
        obs = self.a.normalize({"ts": TS, "candidate_verified": True,
                                "remaining_submissions": 0})
        self.assertNotIn("submit", actions(self.a.propose(obs)))

    def test_invalid_rank_and_score_rejected(self):
        with self.assertRaises(ValueError):
            self.a.normalize({"ts": TS, "rank": 11, "total_teams": 10})
        with self.assertRaises(ValueError):
            self.a.normalize({"ts": TS, "score": 2.0})


class TestStudy(unittest.TestCase):
    def setUp(self):
        self.a = get_adapter("study", {"pass_threshold": 0.65,
                                       "capacity_units_per_day": 1.0})

    def test_behind_plan_and_mock_below_threshold(self):
        obs = self.a.normalize({"ts": TS, "planned_units": 10, "completed_units": 6,
                                "total_units": 20, "mock_score": 0.5})
        acts = actions(self.a.propose(obs))
        self.assertIn("catch_up_study", acts)
        self.assertIn("focus_weak_areas", acts)

    def test_mock_pass_and_coverage(self):
        obs = self.a.normalize({"ts": TS, "planned_units": 10, "completed_units": 10,
                                "total_units": 20, "mock_score": 0.8})
        self.assertIn("mock_gate_passed", actions(self.a.propose(obs)))
        self.assertAlmostEqual(obs.fields["coverage"], 0.5)

    def test_review_quiz_only_with_completed_and_free_slot(self):
        base = {"ts": TS, "planned_units": 1, "completed_units": 1}
        no_free = self.a.normalize({**base, "completed_topics": ["x"],
                                    "free_slot_available": False})
        self.assertNotIn("review_quiz", actions(self.a.propose(no_free)))
        ok = self.a.normalize({**base, "completed_topics": ["x", "y"],
                               "free_slot_available": True})
        self.assertIn("review_quiz", actions(self.a.propose(ok)))
        # 教材名そのものは保持しない
        self.assertNotIn("x", str(ok.fields))

    def test_infeasible_deadline_replans(self):
        obs = self.a.normalize({"ts": TS, "completed_units": 0, "total_units": 100,
                                "deadline_ts": TS + 2 * DAY})
        self.assertIn("replan_study", actions(self.a.propose(obs)))

    def test_completed_over_total_rejected(self):
        with self.assertRaises(ValueError):
            self.a.normalize({"ts": TS, "completed_units": 11, "total_units": 10})


class TestHealth(unittest.TestCase):
    def setUp(self):
        self.a = get_adapter("routine", {"amount_floor": 100.0, "amount_ceiling": 160.0,
                                      "secondary_target": 50.0, "trend_tolerance": 1.0})

    def test_below_floor_raises_never_below(self):
        obs = self.a.normalize({"ts": TS, "amount": 70, "secondary": 60})
        props = self.a.propose(obs)
        raise_p = [p for p in props if p.action == "raise_amount_to_floor"][0]
        self.assertEqual(raise_p.payload["proposed_amount"], 100.0)
        self.assertEqual(raise_p.payload["shortfall"], 30.0)
        for p in props:
            proposed = p.payload.get("proposed_amount")
            if proposed is not None:
                self.assertGreaterEqual(proposed, 100.0)

    def test_metric_cap_and_missing_record(self):
        obs = self.a.normalize({"ts": TS, "amount": 120, "secondary": 30,
                                "days_since_record": 3})
        acts = actions(self.a.propose(obs))
        self.assertIn("add_secondary", acts)
        self.assertIn("request_record", acts)

    def test_trend_deviation(self):
        obs = self.a.normalize({"ts": TS, "metric_a": 82.0, "planned_a": 80.0})
        self.assertIn("review_trend", actions(self.a.propose(obs)))

    def test_goal_change_is_gated(self):
        self.assertEqual(self.a.gate_for("change_amount_target").decision, GATE_HOLD)
        self.assertEqual(self.a.gate_for("goal_change").decision, GATE_HOLD)


class TestSchedule(unittest.TestCase):
    def setUp(self):
        self.a = get_adapter("schedule", {"min_sleep_minutes": 480,
                                          "min_block_minutes": 30})

    def test_free_slot_and_sleep_shortfall(self):
        start = TS
        obs = self.a.normalize({
            "ts": TS, "window": [start, start + 4 * 3600],
            "busy": [[start, start + 3600, "label-dropped"],
                     [start + 3 * 3600, start + 4 * 3600]],
            "sleep_minutes": 420})
        props = self.a.propose(obs)
        acts = actions(props)
        self.assertIn("fill_free_slot", acts)
        change = [p for p in props if p.action == "calendar_change"][0]
        self.assertEqual(change.gate.decision, GATE_HOLD)
        self.assertEqual(change.payload["shortfall_minutes"], 60.0)
        self.assertNotIn("label-dropped", str(obs.fields))

    def test_overlap_detected(self):
        obs = self.a.normalize({"ts": TS, "window": [TS, TS + 7200],
                                "busy": [[TS, TS + 3600], [TS + 1800, TS + 5400]]})
        self.assertIn("resolve_overlap", actions(self.a.propose(obs)))
        self.assertEqual(obs.fields["overlap_count"], 1)

    def test_no_free_slot_no_fill(self):
        obs = self.a.normalize({"ts": TS, "window": [TS, TS + 3600],
                                "busy": [[TS, TS + 3600]]})
        self.assertNotIn("fill_free_slot", actions(self.a.propose(obs)))

    def test_invalid_interval_rejected(self):
        with self.assertRaises(ValueError):
            self.a.normalize({"ts": TS, "busy": [[TS + 10, TS]]})


class TestPersonalDev(unittest.TestCase):
    def setUp(self):
        self.a = get_adapter("dev")

    def test_failing_tests_first_and_no_merge(self):
        obs = self.a.normalize({
            "ts": TS, "tests_passed": 10, "tests_failed": 2,
            "backlog": [{"id": "a", "impact": 5, "effort": 2}]})
        props = self.a.propose(obs)
        self.assertEqual(props[0].action, "fix_failing_tests")
        self.assertNotIn("merge", actions(props))

    def test_backlog_sorted_by_priority(self):
        obs = self.a.normalize({"ts": TS, "backlog": [
            {"id": "low", "impact": 1, "effort": 40, "risk": 9},
            {"id": "high", "impact": 9, "effort": 1, "urgency": 9, "risk": 1}]})
        start = [p for p in self.a.propose(obs)
                 if p.action == "start_backlog_item"][0]
        self.assertEqual(start.payload["item_id"], "high")

    def test_merge_gated_when_tests_pass(self):
        obs = self.a.normalize({
            "ts": TS, "tests_passed": 10, "tests_failed": 0,
            "backlog": [{"id": "a", "impact": 5, "effort": 2}]})
        merge = [p for p in self.a.propose(obs) if p.action == "merge"][0]
        self.assertEqual(merge.gate.decision, GATE_HOLD)


class TestHobby(unittest.TestCase):
    def setUp(self):
        self.a = get_adapter("hobby", {"budget": 150.0, "notify_threshold": 120.0})

    def test_total_cost_comparison_picks_cheapest_usable(self):
        obs = self.a.normalize({"ts": TS, "offers": [
            {"id": "cheap-base", "base_price": 90, "fees": [40, 10], "usable": True},
            {"id": "true-cheap", "base_price": 100, "fees": [5], "usable": True},
            {"id": "unusable", "base_price": 10, "fees": [], "usable": False}]})
        self.assertEqual(obs.metric("cheapest_total"), 105.0)
        notify = [p for p in self.a.propose(obs)
                  if p.action == "notify_price_drop"][0]
        self.assertEqual(notify.payload["offer_id"], "true-cheap")
        self.assertEqual(notify.payload["total_cost"], 105.0)

    def test_purchase_always_gated_and_within_budget(self):
        obs = self.a.normalize({"ts": TS, "offers": [
            {"id": "x", "base_price": 100, "fees_total": 10, "usable": True}]})
        purchase = [p for p in self.a.propose(obs) if p.action == "purchase"][0]
        self.assertEqual(purchase.gate.decision, GATE_HOLD)

    def test_over_budget_keeps_watching(self):
        obs = self.a.normalize({"ts": TS, "offers": [
            {"id": "x", "base_price": 200, "fees": [], "usable": True}]})
        acts = actions(self.a.propose(obs))
        self.assertIn("keep_watching", acts)
        self.assertNotIn("purchase", acts)

    def test_missing_usable_is_unconfirmed_not_purchasable(self):
        """P1(R12): usable の欠測を肯定扱いしない。購入・通知に出さず確認待ち。"""
        for offer in ({"id": "x", "base_price": 100, "fees_total": 10},
                      {"id": "x", "base_price": 100, "fees_total": 10,
                       "usable": None}):
            obs = self.a.normalize({"ts": TS, "offers": [offer]})
            self.assertEqual(obs.metric("usable_offer_count"), 0.0)
            self.assertEqual(obs.metric("unconfirmed_offer_count"), 1.0)
            acts = actions(self.a.propose(obs))
            self.assertEqual(acts, ["confirm_availability"])
            self.assertNotIn("purchase", acts)
            self.assertNotIn("notify_price_drop", acts)

    def test_unconfirmed_offer_never_chosen_even_if_cheaper(self):
        obs = self.a.normalize({"ts": TS, "offers": [
            {"id": "cheap-but-unknown", "base_price": 10},
            {"id": "ok", "base_price": 100, "usable": True}]})
        props = self.a.propose(obs)
        notify = [p for p in props if p.action == "notify_price_drop"][0]
        self.assertEqual(notify.payload["offer_id"], "ok")
        confirm = [p for p in props if p.action == "confirm_availability"][0]
        self.assertEqual(confirm.payload["offer_ids"], ["cheap-but-unknown"])

    def test_no_usable_offers(self):
        obs = self.a.normalize({"ts": TS, "offers": [
            {"id": "x", "base_price": 10, "usable": False}]})
        self.assertEqual(actions(self.a.propose(obs)), ["keep_watching"])


class TestCareer(unittest.TestCase):
    def setUp(self):
        self.a = get_adapter("career", {"max_level": 5,
                                        "factors": {"cloud": 2.0}})

    def test_top_factored_gap(self):
        obs = self.a.normalize({
            "ts": TS, "current": {"cloud": 1, "security": 2},
            "target": {"cloud": 3, "security": 4},
            "deadline_ts": TS + 30 * DAY})
        top = [p for p in self.a.propose(obs) if p.action == "close_top_gap"][0]
        self.assertEqual(top.payload["key"], "cloud")
        self.assertEqual(top.payload["gap"], 2.0)

    def test_all_met_apply_is_gated(self):
        obs = self.a.normalize({"ts": TS, "current": {"cloud": 3},
                                "target": {"cloud": 3}})
        apply_p = [p for p in self.a.propose(obs) if p.action == "apply"][0]
        self.assertEqual(apply_p.gate.decision, GATE_HOLD)

    def test_asset_ratio_and_level_range(self):
        obs = self.a.normalize({"ts": TS, "current": {}, "target": {},
                                "asset_current": 25, "asset_target": 100})
        self.assertAlmostEqual(obs.fields["asset_ratio"], 0.25)
        self.assertIn("review_asset_plan", actions(self.a.propose(obs)))
        with self.assertRaises(ValueError):
            self.a.normalize({"ts": TS, "current": {"cloud": 9},
                              "target": {"cloud": 3}})


if __name__ == "__main__":
    unittest.main()
