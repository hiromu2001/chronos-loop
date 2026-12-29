"""Chronos-Loop レビュー R09-R13 / T11-T18,T23-T24,T28-T30 の回帰試験。

架空データのみ。外部送信・実提出・課金・公開は行わない。
"""
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, time, timezone
from pathlib import Path

from agent_large.contracts.types import TASK_STATES
from agent_large.domains import get_adapter
from agent_large.kernel import Ledger
from agent_large.metrics.collector import diff, snapshot
from agent_large.metrics.kpi import aggregate_kpi
from agent_large.observe import SleepWindow
from agent_large.prodshadow import build_baseline, parse_queue
from agent_large.ui.dashboard import build_dashboard
from agent_large.ui.digest import build_digest
from agent_large.ui.live import (
    dashboard_from_ledger, dashboard_from_queue, generate_live_outputs,
    parse_work_queue,
)


class QueueRoundTripTest(unittest.TestCase):
    def test_all_states_db_projection_ui_metrics_shadow(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "db.sqlite"
            ledger = Ledger(str(db))
            domains = ["research", "study", "routine", "schedule",
                       "dev", "hobby", "career"]
            for i, state in enumerate(TASK_STATES):
                # done は新規登録不可（R04）のため、投影読取の fixture として
                # ready で作ってから台帳行の状態だけを done にする。
                ledger.create_task(f"t:{i}", f"題名{i} | 縦線",
                                   domains[i % len(domains)],
                                   state="ready" if state == "done" else state)
                if state == "done":
                    conn = sqlite3.connect(db)
                    try:
                        conn.execute("UPDATE tasks SET state='done' "
                                     "WHERE task_id=?", (f"t:{i}",))
                        conn.commit()
                    finally:
                        conn.close()
            queue = root / "work-queue.md"
            ledger.write_projection(queue)

            dash = dashboard_from_queue(queue)
            self.assertEqual(dash["overview"]["task_total"], len(TASK_STATES))
            self.assertEqual(dash["source"]["warnings"], [])
            rows = {(tab["domain"], t["task_id"], t["state"], t["title"])
                    for tab in dash["tabs"] for t in tab["tasks"]}
            self.assertEqual(len(rows), len(TASK_STATES))
            self.assertIn(("research", "t:0", "ready", "題名0 | 縦線"), rows)
            for state in TASK_STATES:
                self.assertEqual(dash["overview"]["counts"][state], 1, state)

            record = snapshot(queue_path=queue, ledger_db=db)
            self.assertEqual(record["queue"]["task_total"], len(TASK_STATES))
            self.assertEqual(record["ledger"]["task_total"], len(TASK_STATES))
            self.assertEqual(record["queue"]["task_ids"],
                             record["ledger"]["task_ids"])
            shadow = parse_queue(queue.read_text(encoding="utf-8"))
            self.assertEqual({r["id"] for r in shadow},
                             set(record["queue"]["task_ids"]))

            ledger_dash = dashboard_from_ledger(db)
            self.assertEqual(ledger_dash["overview"]["task_total"],
                             len(TASK_STATES))
            # blocked-gate=要承認、blocked-user-fact=要回答を区別する
            by_kind = ledger_dash["overview"]["approval_counts_by_kind"]
            self.assertEqual(by_kind["gate"], 1)
            self.assertEqual(by_kind["user_fact"], 1)
            self.assertEqual(ledger_dash["overview"]["approval_count"], 2)

    def test_legacy_crlf_colon_failed_held_and_explicit_domain(self):
        text = ("- a:b | failed | 実験の題名 | 次 | x | - | -\r\n"
                "- c | held | 保留 | - | - | - | -")
        tasks, warnings = parse_work_queue(text)
        self.assertEqual([(t.task_id, t.state) for t in tasks],
                         [("a:b", "failed"), ("c", "held")])
        self.assertEqual(warnings, [])
        self.assertEqual(len(parse_queue(text)), 2)

    def test_malformed_and_count_mismatch_warn_without_raw_input(self):
        tasks, warnings = parse_work_queue(
            "- bad | https://example.invalid/x\n")
        self.assertEqual(tasks, [])
        self.assertTrue(warnings)
        self.assertNotIn("example.invalid", str(warnings))

        tasks, warnings = parse_work_queue(
            "# work-queue\n\nrevision: 3\ntasks: 2\n\n"
            "## ready (2)\n\n"
            "| task_id | domain | title | deadline | depends_on |\n"
            "|---|---|---|---|---|\n"
            "| a | study | 題名 |  |  |\n")
        self.assertEqual(len(tasks), 1)
        self.assertTrue(any("mismatch" in w for w in warnings))

    def test_empty_queue_is_waiting_and_night_unmeasured(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            queue = root / "work-queue.md"
            queue.write_text("", encoding="utf-8")
            generate_live_outputs(queue_path=queue, out_dir=root / "out")
            text = (root / "out" / "digest-morning.md").read_text(
                encoding="utf-8")
            self.assertIn("待機中", text)
            self.assertNotIn("稼働ループが継続中", text)
            self.assertIn("夜間の成果: 未測定", text)
        # 観測済みで成果0件は未測定と区別する
        dash = build_dashboard(night_results=[])
        self.assertEqual(dash["overview"]["night_result_count"], 0)
        self.assertIn("夜間の成果: 0件", build_digest(dash, "morning"))


class LedgerReadOnlyTest(unittest.TestCase):
    def test_missing_db_creates_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "sub" / "typo.sqlite"
            with self.assertRaises(FileNotFoundError):
                dashboard_from_ledger(missing)
            self.assertFalse(missing.exists())
            self.assertFalse(missing.parent.exists())
            with self.assertRaises(FileNotFoundError):
                snapshot(ledger_db=missing)
            self.assertFalse(missing.exists())

    def test_wrong_schema_fails_without_ddl(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "empty.sqlite"
            sqlite3.connect(db).close()
            with self.assertRaises(ValueError):
                dashboard_from_ledger(db)
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                tables = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(tables, [])

    def test_db_only_metrics_and_source_change_diff(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "db.sqlite"
            Ledger(str(db)).create_task("x", "集計", "research")
            record = snapshot(ledger_db=db, now=100.0)
            self.assertIsNone(record["queue"])
            self.assertEqual(record["ledger"]["task_total"], 1)
            queue = root / "work-queue.md"
            queue.write_text("- x | ready | 集計\n", encoding="utf-8")
            queue_record = snapshot(queue_path=queue, now=200.0)
            result = diff(queue_record, record)
            self.assertFalse(result["comparable"])
            self.assertEqual(result["reason"], "source_changed")


class DomainStrictnessTest(unittest.TestCase):
    def test_string_bools_rejected(self):
        cases = [
            ("research", {"ts": 100, "candidate_verified": "false",
                          "remaining_submissions": 1}),
            ("study", {"ts": 100, "completed_topics": ["unit"],
                       "free_slot_available": "false"}),
            ("hobby", {"ts": 100, "offers": [
                {"base_price": 1, "usable": "false"}]}),
        ]
        for domain, raw in cases:
            with self.subTest(domain=domain):
                with self.assertRaises(ValueError):
                    get_adapter(domain).normalize(raw)

    def test_missing_counts_do_not_authorize(self):
        research = get_adapter("research")
        obs = research.normalize({"ts": 100, "candidate_verified": True})
        actions = [p.action for p in research.propose(obs)]
        self.assertNotIn("submit", actions)
        self.assertIn("check_remaining_submissions", actions)

        dev = get_adapter("dev")
        obs = dev.normalize({"ts": 100, "tests_passed": 1,
                             "backlog": [{"id": "a", "impact": 4,
                                          "effort": 1}]})
        actions = [p.action for p in dev.propose(obs)]
        self.assertNotIn("merge", actions)
        self.assertIn("check_test_results", actions)

    def test_fractional_and_bool_counts_rejected(self):
        with self.assertRaises(ValueError):
            get_adapter("dev").normalize({"ts": 100, "tests_failed": 0.5})
        with self.assertRaises(ValueError):
            get_adapter("research").normalize(
                {"ts": 100, "remaining_submissions": True})

    def test_verified_submit_still_gated_proposal(self):
        adapter = get_adapter("research")
        obs = adapter.normalize({"ts": 100, "candidate_verified": True,
                                 "remaining_submissions": 1})
        submit = [p for p in adapter.propose(obs) if p.action == "submit"]
        self.assertEqual(len(submit), 1)
        self.assertTrue(submit[0].requires_gate)


class WakeAndBaselineTest(unittest.TestCase):
    def test_wake_plus_five_same_day_and_catchup(self):
        window = SleepWindow(time(22), time(6))
        self.assertEqual(window.wake_summary_at(datetime(2030, 1, 2, 6, 2)),
                         datetime(2030, 1, 2, 6, 5))
        # 未報告なら時刻を過ぎても当日分を回収する。次回予定は別計算。
        self.assertEqual(window.wake_summary_at(datetime(2030, 1, 2, 12, 0)),
                         datetime(2030, 1, 2, 6, 5))
        self.assertTrue(window.wake_summary_due(datetime(2030, 1, 2, 12, 0)))
        self.assertEqual(
            window.next_wake_summary_at(datetime(2030, 1, 2, 12, 0)),
            datetime(2030, 1, 3, 6, 5))
        self.assertEqual(window.wake_summary_at(datetime(2030, 1, 2, 3, 0)),
                         datetime(2030, 1, 2, 6, 5))
        self.assertEqual(window.wake_summary_at(datetime(2030, 1, 2, 23, 0)),
                         datetime(2030, 1, 3, 6, 5))

    def test_same_day_sleep_window(self):
        window = SleepWindow(time(1), time(9))
        self.assertEqual(window.wake_summary_at(datetime(2030, 1, 2, 5, 0)),
                         datetime(2030, 1, 2, 9, 5))
        self.assertEqual(window.wake_summary_at(datetime(2030, 1, 2, 12, 0)),
                         datetime(2030, 1, 2, 9, 5))

    def test_baseline_default_date_and_missing_log_unmeasured(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ops, home = root / "ops", root / "home"
            ops.mkdir()
            home.mkdir()
            tz = timezone(dt.timedelta(hours=9))
            baseline = build_baseline(ops, home, tz=tz)
            self.assertEqual(baseline["window"]["end"],
                             dt.datetime.now(tz).date().isoformat())
            self.assertFalse(baseline["sources"]["feedback_log"]["present"])
            self.assertIsNone(baseline["nudge_proxy"]["total"])
            self.assertIsNone(baseline["nudge_proxy"]["per_day"])
            json.dumps(baseline, ensure_ascii=False)  # 直列化可能

    def test_kpi_zero_baseline_is_undefined_reduction(self):
        report = aggregate_kpi([], observation_days=7,
                               baseline_nudges_per_day=0)
        self.assertIsNone(report.get("催促削減率").value)
        self.assertEqual(report.get("催促ゼロ維持").value, 1.0)
        self.assertIsNone(aggregate_kpi().get("催促発言数(絶対件数)").value)


if __name__ == "__main__":
    unittest.main()
