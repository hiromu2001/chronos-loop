"""T2 OBS-01〜04 テスト。"""
import json
import tempfile
import unittest
from datetime import datetime, time
from pathlib import Path

from agent_large.observe import (
    IntakeGate, NightTask, NocturnalOrchestrator, Poller, SleepWindow,
    WaitingTask, WatchTarget, generate_frontload,
)


class TestPoller(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_initial_silent_then_change_fires_once(self):
        f = self.dir / "a.txt"
        f.write_text("v1")
        p = Poller()
        p.add(WatchTarget("a", path=str(f)))
        self.assertEqual(p.poll(), [])          # 初回初期化は無言
        self.assertEqual(p.poll(), [])          # 変化なし=AI起動0
        f.write_text("v2")
        ev = p.poll()
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0].component, "OBS-01")
        self.assertEqual(ev[0].type, "changed")
        self.assertNotEqual(ev[0].payload["old_digest"],
                            ev[0].payload["new_digest"])
        self.assertEqual(p.poll(), [])          # 同じ変化を二度発火しない

    def test_appeared_disappeared(self):
        f = self.dir / "b.txt"
        p = Poller()
        p.add(WatchTarget("b", path=str(f)))
        self.assertEqual(p.poll(), [])          # 不在で初期化
        f.write_text("x")
        self.assertEqual(p.poll()[0].type, "appeared")
        f.unlink()
        self.assertEqual(p.poll()[0].type, "disappeared")

    def test_volatile_keys_and_whitespace_are_noise(self):
        state = {"score": 0.5, "updated_at": "t1", "note": "a  b"}
        p = Poller()
        p.add(WatchTarget("v", value_fn=lambda: dict(state)))
        p.poll()
        state.update(updated_at="t2", note="a b")
        self.assertEqual(p.poll(), [])          # 揮発キー・空白ゆらぎは無視
        state["score"] = 0.6
        self.assertEqual(len(p.poll()), 1)

    def test_float_tolerance(self):
        val = {"x": 100.0}
        p = Poller()
        p.add(WatchTarget("v", value_fn=lambda: dict(val), float_tolerance=1.0))
        p.poll()
        val["x"] = 100.4
        self.assertEqual(p.poll(), [])
        val["x"] = 105.0
        self.assertEqual(len(p.poll()), 1)

    def test_ignore_patterns_in_file(self):
        f = self.dir / "log.txt"
        f.write_text("result=ok\nchecked_at=1\n")
        p = Poller()
        p.add(WatchTarget("l", path=str(f), ignore_patterns=(r"^checked_at=",)))
        p.poll()
        f.write_text("result=ok\nchecked_at=2\n")
        self.assertEqual(p.poll(), [])
        f.write_text("result=ng\nchecked_at=2\n")
        self.assertEqual(len(p.poll()), 1)

    def test_confirm_polls_suppresses_transient(self):
        val = {"x": 1}
        p = Poller()
        p.add(WatchTarget("v", value_fn=lambda: dict(val), confirm_polls=2))
        p.poll()
        val["x"] = 2
        self.assertEqual(p.poll(), [])          # 1回目では発火しない
        val["x"] = 1
        self.assertEqual(p.poll(), [])          # 戻れば候補消滅
        val["x"] = 3
        self.assertEqual(p.poll(), [])
        self.assertEqual(len(p.poll()), 1)      # 2回連続で発火

    def test_error_threshold(self):
        def boom():
            raise RuntimeError("down")
        p = Poller()
        p.add(WatchTarget("e", value_fn=lambda: {"x": 1}, error_threshold=2))
        p.poll()
        p.targets["e"].value_fn = boom
        self.assertEqual(p.poll(), [])          # 一過性はノイズ
        ev = p.poll()
        self.assertEqual(ev[0].type, "poll_error")
        self.assertEqual(p.poll(), [])          # 同じ障害を繰り返し発火しない

    def test_state_persistence_and_corruption(self):
        f = self.dir / "a.txt"
        f.write_text("v1")
        state = self.dir / "state.json"
        p = Poller(str(state))
        p.add(WatchTarget("a", path=str(f)))
        p.poll()
        p2 = Poller(str(state))                 # 再起動しても再初期化しない
        p2.add(WatchTarget("a", path=str(f)))
        self.assertEqual(p2.poll(), [])
        f.write_text("v2")
        self.assertEqual(len(p2.poll()), 1)
        state.write_text("{broken")
        p3 = Poller(str(state))
        self.assertTrue(p3.state_recovered)
        p3.add(WatchTarget("a", path=str(f)))
        self.assertEqual(p3.poll(), [])         # 破損時は無言再初期化

    def test_target_validation(self):
        with self.assertRaises(ValueError):
            WatchTarget("x")
        with self.assertRaises(ValueError):
            WatchTarget("x", path="/tmp/a", value_fn=lambda: 1)


class TestFrontload(unittest.TestCase):
    def test_three_branches_ready(self):
        subs = generate_frontload([WaitingTask(
            "t1", "採点待ち", "blocked-limit", domain="d",
            next_on_success="次工程を提出準備", failure_triage="切り分け",
            independent_verification="反例検証")])
        self.assertEqual(len(subs), 3)
        self.assertTrue(all(s.state == "ready" for s in subs))
        by = {s.branch: s for s in subs}
        self.assertEqual(by["independent_verification"].execution_mode, "execute")
        self.assertFalse(by["independent_verification"].speculative)
        self.assertEqual(by["success_branch"].execution_mode, "prepare_only")
        self.assertTrue(by["success_branch"].requires_user_gate)  # 提出含む
        self.assertIn("rollback", by["failure_branch"].auto_action_log_line())

    def test_non_waiting_skipped_and_idempotent(self):
        tasks = [WaitingTask("a", "x", "done"), WaitingTask("b", "y", "ready"),
                 WaitingTask("c", "z", "running")]
        subs = generate_frontload(tasks)
        self.assertEqual({s.parent_id for s in subs}, {"c"})
        again = generate_frontload(tasks, existing_ids=[s.task_id for s in subs])
        self.assertEqual(again, [])

    def test_priority_deadline_and_cap(self):
        tasks = [WaitingTask("far", "x", "scheduled", priority=50,
                             deadline_ts=10_000_000),
                 WaitingTask("near", "y", "scheduled", priority=50,
                             deadline_ts=3600)]
        subs = generate_frontload(tasks, now_ts=0, max_total=3)
        self.assertEqual(len(subs), 3)
        self.assertTrue(all(s.parent_id == "near" for s in subs))
        self.assertEqual(subs[0].branch, "independent_verification")


class TestNocturnal(unittest.TestCase):
    def setUp(self):
        self.win = SleepWindow(bedtime=time(22, 0), wake=time(6, 0))
        self.orch = NocturnalOrchestrator(self.win)

    def test_sleep_window_cross_midnight(self):
        self.assertTrue(self.win.is_sleeping(datetime(2026, 1, 1, 23, 0)))
        self.assertTrue(self.win.is_sleeping(datetime(2026, 1, 2, 3, 0)))
        self.assertFalse(self.win.is_sleeping(datetime(2026, 1, 2, 6, 0)))
        self.assertFalse(self.win.is_sleeping(datetime(2026, 1, 1, 12, 0)))
        self.assertEqual(self.win.phase(datetime(2026, 1, 1, 22, 10)), "N1")
        self.assertEqual(self.win.phase(datetime(2026, 1, 2, 2, 0)), "N2")
        self.assertEqual(self.win.phase(datetime(2026, 1, 2, 5, 45)), "N3")
        self.assertEqual(self.win.phase(datetime(2026, 1, 2, 12, 0)), "day")
        self.assertEqual(self.win.wake_summary_at(datetime(2026, 1, 2, 3, 0)),
                         datetime(2026, 1, 2, 6, 5))

    def test_same_day_window(self):
        win = SleepWindow(bedtime=time(1, 0), wake=time(9, 0))
        self.assertTrue(win.is_sleeping(datetime(2026, 1, 1, 5, 0)))
        self.assertFalse(win.is_sleeping(datetime(2026, 1, 1, 23, 0)))

    def test_quiet_lock_queues_even_emergency(self):
        night = datetime(2026, 1, 2, 3, 0)
        self.assertFalse(self.orch.should_notify(night, "emergency"))
        self.assertEqual(self.orch.notify_or_queue(night, "障害", "emergency"),
                         "queued")
        self.assertEqual(self.orch.notify_or_queue(
            datetime(2026, 1, 2, 12, 0), "通常"), "notify")

    def test_failure_disables_domain_and_morning_top(self):
        night = datetime(2026, 1, 2, 3, 0)
        ev = self.orch.report_failure(night, "domain-a", "boom",
                                      pending_effects=["effect-1"])
        self.assertEqual(ev.payload["disabled_key"], "DISABLED.domain.domain-a")
        self.assertTrue(ev.payload["morning_top"])
        self.assertFalse(ev.payload["notified"])
        self.assertFalse(self.orch.is_domain_enabled("domain-a"))
        self.assertTrue(self.orch.is_domain_enabled("domain-b"))
        report = self.orch.morning_report(datetime(2026, 1, 2, 6, 5))
        self.assertEqual(report["top_alerts"][0]["domain"], "domain-a")
        self.assertEqual(report["top_alerts"][0]["pending_effects"], ["effect-1"])
        # 再有効化は明示確認がある時だけ
        self.assertFalse(self.orch.reenable("domain-a", confirmed=False))
        self.assertTrue(self.orch.reenable("domain-a", confirmed=True))
        self.assertTrue(self.orch.is_domain_enabled("domain-a"))

    def test_plan_night_excludes_disabled_gate_and_over_budget(self):
        self.orch.report_failure(datetime(2026, 1, 2, 3, 0), "bad", "x")
        tasks = [NightTask("t1", "a", domain="ok", priority=90, est_minutes=60),
                 NightTask("t2", "b", domain="bad", priority=99, est_minutes=10),
                 NightTask("t3", "c", domain="ok", priority=80, est_minutes=10,
                           requires_user_gate=True),
                 NightTask("t4", "d", domain="ok", priority=70, est_minutes=60)]
        plan = self.orch.plan_night(tasks, budget_minutes=90)
        self.assertEqual([t.task_id for t in plan["selected"]], ["t1"])
        reasons = {h["task_id"]: h["reason"] for h in plan["held"]}
        self.assertEqual(reasons, {"t2": "domain_disabled", "t3": "user_gate",
                                   "t4": "budget"})

    def test_state_persistence_and_ack(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "night.json")
            orch = NocturnalOrchestrator(self.win, path)
            orch.report_failure(datetime(2026, 1, 2, 3, 0), "dom", "err")
            orch.record_result("t1", "done")
            orch2 = NocturnalOrchestrator(self.win, path)
            self.assertFalse(orch2.is_domain_enabled("dom"))
            report = orch2.morning_report(datetime(2026, 1, 2, 6, 5))
            self.assertEqual(len(report["night_results"]), 1)
            orch2.ack_morning_report()
            report2 = orch2.morning_report(datetime(2026, 1, 2, 6, 5))
            self.assertEqual(report2["night_results"], [])
            self.assertEqual(len(report2["top_alerts"]), 1)  # DISABLEDは残る


class TestIntake(unittest.TestCase):
    def setUp(self):
        self.written = []
        self.gate = IntakeGate(sink=self.written.append)

    def test_text_extraction_accepted(self):
        r = self.gate.ingest("指標A 75.2kg 歩数 10234歩")
        self.assertEqual(r.status, "accepted")
        self.assertEqual(r.accepted["metric_a"], 75.2)
        self.assertEqual(r.accepted["steps"], 10234)
        self.assertEqual(self.written, [r.accepted])

    def test_key_value_and_json(self):
        r = self.gate.ingest("metric_a=70.0 metric_b=1800")
        self.assertEqual(r.accepted, {"metric_a": 70.0, "metric_b": 1800})
        r2 = self.gate.ingest('{"steps": 5000, "pages": 12}')
        self.assertEqual(r2.status, "accepted")
        self.assertEqual(r2.accepted["pages"], 12)

    def test_low_confidence_not_written_until_confirm(self):
        r = self.gate.ingest({"metric_a": 75.0, "steps": 9000},
                             confidences={"metric_a": 0.5})
        self.assertEqual(r.status, "partial")
        self.assertEqual(r.accepted, {"steps": 9000})
        self.assertEqual(r.pending, {"metric_a": 75.0})
        self.assertEqual(self.written, [{"steps": 9000}])  # 正本に書かない
        prompt = self.gate.confirmation_prompt(r.record_id)
        self.assertIn("metric_a=75.0", prompt)
        self.assertIsNone(self.gate.confirmation_prompt(r.record_id))  # 1回だけ
        done = self.gate.confirm(r.record_id, corrections={"metric_a": 74.8})
        self.assertEqual(done.status, "accepted")
        self.assertEqual(self.written[-1], {"metric_a": 74.8})
        self.assertEqual(self.gate.pending_count, 0)

    def test_out_of_range_is_pending(self):
        r = self.gate.ingest("指標A 999kg")
        self.assertEqual(r.status, "pending_confirmation")
        self.assertEqual(self.written, [])
        self.assertTrue(self.gate.reject(r.record_id))
        self.assertIsNone(self.gate.confirm(r.record_id))

    def test_duplicate_and_empty(self):
        self.gate.ingest("歩数 100歩")
        r = self.gate.ingest("歩数 100歩")
        self.assertEqual(r.status, "duplicate")
        self.assertEqual(len(self.written), 1)  # 二重書きしない
        self.assertEqual(self.gate.ingest("何もない").status, "empty")

    def test_threshold_validation(self):
        with self.assertRaises(ValueError):
            IntakeGate(threshold=0)
        strict = IntakeGate(sink=self.written.append, threshold=0.99)
        r = strict.ingest({"steps": 10})  # 既定信頼度0.98 < 0.99
        self.assertEqual(r.status, "pending_confirmation")


if __name__ == "__main__":
    unittest.main()
