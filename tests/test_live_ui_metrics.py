"""担当D: UI実データ接続・朝夜ダイジェスト接続・評価計測開始のテスト。架空データのみ。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.metrics.collector import diff, read_snapshots, record_snapshot, snapshot
from agent_large.ui.live import (
    dashboard_from_ledger, dashboard_from_queue, generate_live_outputs,
    infer_domain, parse_work_queue, redact,
)

QUEUE = """# 作業キュー
- exp-x | running | 実験探索 | 次stage実行 | 担当A | - | 提出恒常許可
- sub-y | blocked-gate | 提出安全化 | 了承待ち | 担当B | - | ユーザー了承
- routine-z | blocked-user-fact | 指標記録 | ユーザーから受領 | ユーザー | - | 推定しない
- study-a | ready | 基本情報 第3章 | 過去問 | ユーザー | - | -
- dev-b | done | 仕組み実装 https://example.invalid/x | 完了 | 担当C | - | -
- dev-b | done | 重複行 | - | - | - | -
- weird | unknown-state | 変な状態 | - | - | - | -
- broken | only-two
"""


class ParseQueueTest(unittest.TestCase):
    def test_parse_counts_warnings_and_domains(self):
        tasks, warnings = parse_work_queue(QUEUE)
        self.assertEqual(len(tasks), 6)  # 重複1・列不足1を除く
        self.assertEqual(len(warnings), 3)  # 重複・未知状態・列不足
        by_id = {t.task_id: t for t in tasks}
        self.assertEqual(by_id["exp-x"].domain, "research")
        self.assertEqual(by_id["routine-z"].domain, "routine")
        self.assertEqual(by_id["study-a"].domain, "study")
        self.assertEqual(by_id["weird"].state, "held")

    def test_infer_domain_defaults_dev(self):
        self.assertEqual(infer_domain("x", "何か", ""), "dev")
        self.assertEqual(infer_domain("x", "旅行の便", ""), "schedule")

    def test_redact_counts(self):
        text, n = redact("see https://example.invalid/a and " + "a" + "@" + "b.example")
        self.assertEqual(n, 2)
        self.assertNotIn("example.invalid", text)


class LiveDashboardTest(unittest.TestCase):
    def _queue_file(self, td):
        p = Path(td) / "work-queue.md"
        p.write_text(QUEUE, encoding="utf-8")
        return p

    def test_dashboard_from_queue_approvals_and_loops(self):
        with tempfile.TemporaryDirectory() as td:
            dash = dashboard_from_queue(self._queue_file(td))
            self.assertEqual(dash["overview"]["task_total"], 6)
            self.assertEqual(dash["overview"]["approval_count"], 2)  # gate+user-fact
            self.assertEqual(dash["overview"]["running_loop_count"], 1)
            self.assertGreaterEqual(dash["source"]["redactions"], 1)  # URL伏せ
            self.assertEqual(len(dash["source"]["warnings"]), 3)

    def test_generate_outputs_and_core_refusal(self):
        with tempfile.TemporaryDirectory() as td:
            queue = self._queue_file(td)
            out = Path(td) / "live"
            result = generate_live_outputs(queue, out, "12/30")
            for path in result["files"].values():
                self.assertTrue(Path(path).exists(), path)
            html = Path(result["files"]["dashboard_html"]).read_text(encoding="utf-8")
            self.assertNotIn("example.invalid", html)
            morning = Path(result["files"]["digest_morning"]).read_text(encoding="utf-8")
            evening = Path(result["files"]["digest_evening"]).read_text(encoding="utf-8")
            self.assertIn("朝まとめ", morning)
            self.assertIn("就寝前まとめ", evening)
            self.assertIn("承認待ち", morning)
            core = Path(__file__).resolve().parents[1] / "agent_large" / "ui"
            with self.assertRaises(ValueError):
                generate_live_outputs(queue, core / "live-out", "12/30")

    def test_dashboard_from_ledger_unresolved_effect_is_approval(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "db.sqlite")
            led = Ledger(db)
            led.create_task("a", "探索タスク", domain="research")
            led.transition("a", "running")
            runner = TwoPhaseRunner(led)
            runner.run("a", {"v": 1}, lambda: (_ for _ in ()).throw(RuntimeError("不明")))
            dash = dashboard_from_ledger(db)
            self.assertEqual(dash["overview"]["task_total"], 1)
            self.assertEqual(dash["overview"]["approval_count"], 1)  # unknown効果
            self.assertTrue(dash["source"]["chain_ok"])


class MetricsCollectorTest(unittest.TestCase):
    def test_baseline_append_and_diff(self):
        with tempfile.TemporaryDirectory() as td:
            queue = Path(td) / "work-queue.md"
            queue.write_text(QUEUE, encoding="utf-8")
            state = Path(td) / "metrics" / "snapshots.jsonl"
            first = record_snapshot(state, queue_path=queue, now=1_700_000_000.0)
            self.assertTrue(first["record"]["is_baseline"])
            self.assertIsNone(first["diff_vs_baseline"])
            # 催促は未注入なので未測定（0と偽らない）
            self.assertIsNone(first["record"]["kpi"]["催促発言数(絶対件数)"])
            self.assertIn("催促発言数(絶対件数)", first["record"]["kpi_unmeasured"])
            queue.write_text(QUEUE + "- new-1 | ready | 新規 | - | - | - | -\n",
                             encoding="utf-8")
            second = record_snapshot(state, queue_path=queue,
                                     now=1_700_000_000.0 + 86400)
            self.assertFalse(second["record"]["is_baseline"])
            self.assertEqual(second["diff_vs_baseline"]["task_total_delta"], 1)
            self.assertEqual(second["diff_vs_baseline"]["elapsed_days"], 1.0)
            self.assertEqual(len(read_snapshots(state)), 2)  # 追記のみ・過去行保持

    def test_snapshot_with_ledger_counts_unresolved(self):
        with tempfile.TemporaryDirectory() as td:
            queue = Path(td) / "work-queue.md"
            queue.write_text(QUEUE, encoding="utf-8")
            db = str(Path(td) / "db.sqlite")
            runner = TwoPhaseRunner(Ledger(db))
            runner.run("t", {"v": 1}, lambda: {"ok": 1})
            record = snapshot(queue_path=queue, ledger_db=db, now=1_700_000_000.0)
            self.assertEqual(record["ledger"]["unresolved_effects"], 0)
            self.assertTrue(record["ledger"]["chain_ok"])
            self.assertEqual(record["queue"]["task_total"], 6)

    def test_core_state_refused(self):
        core = Path(__file__).resolve().parents[1] / "agent_large" / "metrics"
        with tempfile.TemporaryDirectory() as td:
            queue = Path(td) / "work-queue.md"
            queue.write_text(QUEUE, encoding="utf-8")
            with self.assertRaises(ValueError):
                record_snapshot(core / "snapshots.jsonl", queue_path=queue)


if __name__ == "__main__":
    unittest.main()
