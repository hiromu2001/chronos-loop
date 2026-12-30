"""Astra P1 (R09〜R16) の追加試験。架空データのみ。

1 キュー隔離 / 2 同一スナップショット / 3 dispatching の区別と停止理由 /
4 usable 欠測 / 5 実測 KPI / 6 実設定の閾値変更 / 7 外部スキル正常系 /
8 シャドウ・ドリル失敗の非0終了 (+R16 の参照関数・入力異常)
"""
import datetime as dt
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from agent_large.domains.pipeline import propose_from_config, proposals_for_display
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.metrics.collector import load_kpi_inputs, snapshot
from agent_large.metrics.kpi import aggregate_kpi
from agent_large.prodshadow import __main__ as shadow_cli
from agent_large.prodshadow.runner import (ShadowPreflightError, preflight_shadow,
                                           run_cycle)
from agent_large.safety.killswitch import KillSwitch
from agent_large.ui.digest import build_digest
from agent_large.ui.live import (dashboard_from_ledger, dashboard_from_queue,
                                 generate_live_outputs, read_ledger_snapshot)

ROOT = Path(__file__).resolve().parents[1]
LOCAL_TZ = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime(2030, 1, 15, 20, 0, tzinfo=LOCAL_TZ)
TS = 1_700_000_000.0

GOOD_QUEUE = ("# 作業キュー\n"
              "- a | running | 作業A | 次 | x | 2030-01-15T21:00 cron-a | -\n"
              "- b | blocked-gate | 作業B | 了承待ち | ユーザー | - | -\n")
# 宣言件数 (3) と読めた件数 (2) が合わない投影形式
MISMATCH_QUEUE = ("# work-queue（台帳投影）\n\ntasks: 3\n\n"
                  "## ready (2)\n\n"
                  "| task_id | domain | title | deadline | depends_on |\n"
                  "|---|---|---|---|---|\n"
                  "| t1 | dev | one |  |  |\n"
                  "| t2 | dev | two |  |  |\n")
# 比較相手 (参照実装) の最小スタブは既存試験のものを使う
from tests.test_prodshadow import STUB
STUB_NO_SCAN = "x = 1\n"


def _ops(tmp: Path, queue: str, stub: str = STUB):
    ops, state = tmp / "ops", tmp / "state"
    ops.mkdir()
    (ops / "work-queue.md").write_text(queue, encoding="utf-8")
    (ops / "queue-advance.py").write_text(stub, encoding="utf-8")
    return ops, state


def _ref_sha(ops):
    import hashlib
    return hashlib.sha256((ops / "queue-advance.py").read_bytes()).hexdigest()


class QuarantineTest(unittest.TestCase):
    """P1-1 / R09: 読取不能・件数不一致のキューは自動処理と一致率から保留する。"""

    def test_count_mismatch_queue_is_quarantined(self):
        with tempfile.TemporaryDirectory() as td:
            ops, state = _ops(Path(td), MISMATCH_QUEUE)
            r = run_cycle(ops, state, NOW)
            self.assertTrue(r.queue_quarantined)
            self.assertTrue(any("count_mismatch" in w for w in r.queue_warnings))
            # 一致率・自動処理の対象にしない (100%にもしない)
            self.assertEqual(r.shadow_cases, 0)
            self.assertEqual(r.shadow_agreement, 0.0)
            self.assertEqual(r.frontload_subtasks, 0)
            self.assertEqual(r.findings, [])
            self.assertTrue(any(x.startswith("queue_quarantined")
                                for x in r.failure_reasons()))
            self.assertIn("quarantined=1", r.render())

    def test_cli_exits_nonzero_for_quarantined_queue(self):
        with tempfile.TemporaryDirectory() as td:
            ops, state = _ops(Path(td), MISMATCH_QUEUE)
            with mock.patch("sys.stderr"):
                rc = shadow_cli.main(["cycle", "--ops", str(ops),
                                      "--state", str(state)])
            self.assertEqual(rc, 1)

    def test_clean_queue_is_not_quarantined(self):
        with tempfile.TemporaryDirectory() as td:
            ops, state = _ops(Path(td), GOOD_QUEUE)
            r = run_cycle(ops, state, NOW,
                          approved_reference_sha256=_ref_sha(ops))
            self.assertFalse(r.queue_quarantined)
            self.assertEqual(r.queue_warnings, [])
            self.assertEqual(r.shadow_matched, r.shadow_cases)
            self.assertGreater(r.shadow_cases, 0)
            # 最小の試験環境には本番の経路が無いので、残る理由は経路欠落だけ
            self.assertEqual([x.split(":")[0] for x in r.failure_reasons()],
                             ["routes_missing"])

    def test_dashboard_queue_with_warnings_holds_next_steps(self):
        with tempfile.TemporaryDirectory() as td:
            q = Path(td) / "q.md"
            q.write_text(MISMATCH_QUEUE, encoding="utf-8")
            out = generate_live_outputs(q, Path(td) / "out")
            self.assertTrue(out["source"]["quarantined"])
            morning = Path(out["files"]["digest_morning"]).read_text("utf-8")
            self.assertIn("保留します", morning)
            self.assertNotIn("✅着手可能", morning)


class ShadowExitCodeTest(unittest.TestCase):
    """P1-8 / R09 R16: 失敗は非0。参照関数・入力異常は処理前に止める。"""

    def test_drill_failure_is_nonzero(self):
        with tempfile.TemporaryDirectory() as td:
            ops, state = _ops(Path(td), GOOD_QUEUE)
            failed = {"ok": False, "switch_generation": 1,
                      "rollback_generation": 2, "rejected": {},
                      "final_writer": "new", "reconciled": False}
            with mock.patch.object(shadow_cli, "drill", return_value=failed), \
                    mock.patch("sys.stderr"):
                rc = shadow_cli.main(["drill", "--ops", str(ops),
                                      "--state", str(state)])
            self.assertEqual(rc, 1)

    def test_drill_exception_is_nonzero_without_raw_message(self):
        with tempfile.TemporaryDirectory() as td:
            ops, state = _ops(Path(td), GOOD_QUEUE)
            with mock.patch.object(shadow_cli, "drill",
                                   side_effect=RuntimeError("raw-detail-xyz")), \
                    mock.patch("sys.stderr"):
                rc = shadow_cli.main(["drill", "--ops", str(ops),
                                      "--state", str(state)])
            self.assertEqual(rc, 1)
            saved = (state / "switch-drill.json").read_text("utf-8")
            self.assertNotIn("raw-detail-xyz", saved)
            self.assertIn("RuntimeError", saved)

    def test_drill_success_is_zero(self):
        with tempfile.TemporaryDirectory() as td:
            ops, state = _ops(Path(td), GOOD_QUEUE)
            rc = shadow_cli.main(["drill", "--ops", str(ops), "--state", str(state)])
            self.assertEqual(rc, 0)

    def test_cycle_disagreement_is_nonzero(self):
        stub = ('import datetime as dt\n'
                'def scan(qtext, now):\n'
                '    return [("NG", "常に違う", "zzz", "")]\n')
        with tempfile.TemporaryDirectory() as td:
            ops, state = _ops(Path(td), GOOD_QUEUE, stub)
            r = run_cycle(ops, state, NOW,
                          approved_reference_sha256=_ref_sha(ops))
            self.assertTrue(any(x.startswith("shadow_disagreement")
                                for x in r.failure_reasons()))
            with mock.patch("sys.stderr"):
                rc = shadow_cli.main(["cycle", "--ops", str(ops),
                                      "--state", str(Path(td) / "state2")])
            self.assertEqual(rc, 1)

    def test_reference_without_scan_function_stops_before_replica(self):
        with tempfile.TemporaryDirectory() as td:
            ops, state = _ops(Path(td), GOOD_QUEUE, STUB_NO_SCAN)
            with self.assertRaises(ShadowPreflightError):
                preflight_shadow(ops)
            with self.assertRaises(ShadowPreflightError):
                run_cycle(ops, state, NOW)
            self.assertFalse(state.exists())

    def test_reference_with_wrong_signature_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            ops, _ = _ops(Path(td), GOOD_QUEUE, "def scan(only_one):\n    return []\n")
            with self.assertRaises(ShadowPreflightError):
                preflight_shadow(ops)

    def test_empty_and_non_utf8_queue_are_input_errors(self):
        with tempfile.TemporaryDirectory() as td:
            ops, _ = _ops(Path(td), "   \n")
            with self.assertRaises(ShadowPreflightError):
                preflight_shadow(ops)
            (ops / "work-queue.md").write_bytes(b"\xff\xfe\x00bad")
            with self.assertRaises(ShadowPreflightError):
                preflight_shadow(ops)


class SnapshotConsistencyTest(unittest.TestCase):
    """P1-2 / R10: 投影・集計・revision は同じ時点から作る。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "l.db")
        self.led = Ledger(self.db)
        for i in range(3):
            self.led.create_task(f"t{i}", f"task {i}", domain="dev")

    def test_snapshot_revision_matches_its_own_tasks(self):
        snap = self.led.read_snapshot()
        self.led.create_task("late", "added after", domain="dev")  # 取得後の書込
        text = self.led.render_work_queue(snap)
        self.assertIn(f"revision: {snap['revision']}", text)
        self.assertIn("tasks: 3", text)
        self.assertNotIn("late", text)
        self.assertGreater(self.led.revision(), snap["revision"])
        self.assertEqual(self.led.counts_by_state(snap)["ready"], 3)

    def test_projection_result_describes_what_was_written(self):
        out = Path(self.tmp.name) / "wq.md"
        meta = self.led.write_projection(out)
        written = out.read_text("utf-8")
        self.assertIn(f"revision: {meta['revision']}", written)
        self.assertEqual(meta["counts"]["ready"], 3)
        self.assertTrue(self.led.verify_projection(out))

    def test_dashboard_can_be_built_from_a_given_snapshot(self):
        snap = read_ledger_snapshot(self.db)
        self.led.create_task("late", "added after", domain="dev")
        dash = dashboard_from_ledger(self.db, snapshot=snap)
        self.assertEqual(dash["source"]["revision"], snap["revision"])
        self.assertEqual(dash["source"]["task_count"], 3)


class DispatchingStateTest(unittest.TestCase):
    """P1-3 / R11: 実行中と回復待ちを分け、停止理由を朝報の先頭に出す。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "l.db")
        self.clock = lambda: 1000.0
        self.led = Ledger(self.db, clock=self.clock)
        self.runner = TwoPhaseRunner(self.led, clock=self.clock)

    def _hold_dispatching(self):
        entered, release = threading.Event(), threading.Event()
        # R09: タスク行が0件で効果だけある台帳は「読めない入力」として隔離されるため、
        # 実運用と同じくタスク行を持たせる (安全側の期待値更新)
        self.led.create_task("t", "実行中の作業", domain="dev")
        lease = self.led.acquire_lease("res", "w", 10, now=1000.0)

        def effect():
            entered.set()
            release.wait(10)
            return "ok"
        th = threading.Thread(target=lambda: self.runner.run(
            "t", {"v": 1}, effect, lease=lease))
        th.start()
        self.assertTrue(entered.wait(10))
        return th, release

    def test_live_lease_is_running_expired_lease_is_recovery_pending(self):
        th, release = self._hold_dispatching()
        try:
            running = dashboard_from_ledger(
                self.db, snapshot=read_ledger_snapshot(self.db, now=1005.0))
            kinds = running["overview"]["approval_counts_by_kind"]
            self.assertEqual(kinds["recovery"], 0)
            pending = dashboard_from_ledger(
                self.db, snapshot=read_ledger_snapshot(self.db, now=2000.0))
            kinds = pending["overview"]["approval_counts_by_kind"]
            self.assertEqual(kinds["recovery"], 1)
            card = [a for a in pending["overview"]["approvals"]
                    if a["kind"] == "recovery"][0]
            self.assertIn("回復待ち", card["title"])
            text = build_digest(pending, "morning", "2030-01-15")
            self.assertIn("回復待ち1件", text)
        finally:
            release.set()
            th.join(10)

    def test_stop_reason_is_first_line_of_morning_digest(self):
        ks_dir = Path(self.tmp.name) / "ks"
        ks_dir.mkdir()
        KillSwitch(ks_dir).trip("global", "", reason="架空の停止理由 abc")
        q = Path(self.tmp.name) / "q.md"
        q.write_text(GOOD_QUEUE, encoding="utf-8")
        out = generate_live_outputs(q, Path(self.tmp.name) / "out",
                                    killswitch_dir=ks_dir)
        lines = Path(out["files"]["digest_morning"]).read_text("utf-8").splitlines()
        self.assertTrue(lines[0].startswith("件名:"))
        self.assertIn("停止理由", lines[1])
        self.assertIn("架空の停止理由 abc", lines[1])
        html = Path(out["files"]["dashboard_html"]).read_text("utf-8")
        self.assertIn("停止理由: 架空の停止理由 abc", html)

    def test_unreadable_stop_info_is_shown_as_stop(self):
        ks_dir = Path(self.tmp.name) / "ks"
        ks_dir.mkdir()
        (ks_dir / "DISABLED").write_text("[1, 2]", encoding="utf-8")
        q = Path(self.tmp.name) / "q.md"
        q.write_text(GOOD_QUEUE, encoding="utf-8")
        out = generate_live_outputs(q, Path(self.tmp.name) / "out",
                                    killswitch_dir=ks_dir)
        morning = Path(out["files"]["digest_morning"]).read_text("utf-8")
        self.assertIn("停止理由", morning.splitlines()[1])


class MeasuredKpiTest(unittest.TestCase):
    """P1-5 / R13: 作業時間・催促・採用成果・見落とし・未観測日を実測できる。"""

    def test_unmeasured_stays_none_not_zero(self):
        report = aggregate_kpi()
        for name in ("本人の作業時間(合計)", "観測日数", "未観測日数",
                     "見落とし件数", "採用成果数"):
            self.assertIsNone(report.get(name).value, name)

    def test_work_minutes_observed_and_unobserved_days(self):
        report = aggregate_kpi(
            user_work_minutes={"2030-01-01": 60, "2030-01-02": 30},
            observed_dates=["2030-01-01", "2030-01-02", "2030-01-04", "2029-12-31"],
            window=["2030-01-01", "2030-01-07"], oversights=2)
        self.assertEqual(report.get("本人の作業時間(合計)").value, 90.0)
        self.assertEqual(report.get("本人の作業時間(記録日平均)").value, 45.0)
        self.assertEqual(report.get("観測日数").value, 3.0)      # 窓外の日は数えない
        self.assertEqual(report.get("未観測日数").value, 4.0)
        self.assertEqual(report.get("見落とし件数").value, 2.0)

    def test_invalid_inputs_are_rejected_not_silently_zeroed(self):
        bad = ({"user_work_minutes": {"2030-01-01": -5}},
               {"user_work_minutes": {"not-a-date": 5}},
               {"user_work_minutes": {"2030-01-01": True}},
               {"oversights": -1}, {"oversights": float("nan")},
               {"observed_dates": ["2030-01-01"], "window": ["2030-01-09", "2030-01-01"]})
        for kwargs in bad:
            with self.assertRaises(ValueError, msg=str(kwargs)):
                aggregate_kpi(**kwargs)

    def test_snapshot_and_input_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "kpi.json"
            f.write_text(json.dumps({
                "user_work_minutes": {"2030-01-01": 20},
                "observed_dates": ["2030-01-01"],
                "window": ["2030-01-01", "2030-01-03"], "oversights": 0}),
                encoding="utf-8")
            q = Path(td) / "q.md"
            q.write_text(GOOD_QUEUE, encoding="utf-8")
            rec = snapshot(queue_path=q, now=TS, **load_kpi_inputs(f))
            self.assertEqual(rec["kpi"]["未観測日数"], 2.0)
            self.assertEqual(rec["kpi"]["見落とし件数"], 0.0)   # 0件と未測定は別
            self.assertNotIn("見落とし件数", rec["kpi_unmeasured"])
            self.assertIn("本人の作業時間(合計)", rec["kpi"])
            f.write_text(json.dumps({"surprise": 1}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_kpi_inputs(f)


class ConfigThresholdIntegrationTest(unittest.TestCase):
    """P1-6 / R14: 実設定ファイルの閾値 0.6→0.8 で、同じ 0.7 の入力の提案と表示が変わる。"""

    def _write_config(self, path: Path, threshold: float) -> None:
        cfg = json.loads((ROOT / "config" / "domains.example.json").read_text("utf-8"))
        for d in cfg["domains"]:
            if d["id"] == "study":
                d["thresholds"]["pass_threshold"] = threshold
        path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def test_changing_threshold_changes_proposal_and_display(self):
        inputs = {"study": {"ts": TS, "mock_score": 0.7}}
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            config = td / "domains.local.json"
            queue = td / "q.md"
            queue.write_text(GOOD_QUEUE, encoding="utf-8")
            seen = {}
            for threshold in (0.6, 0.8):
                self._write_config(config, threshold)
                proposals = propose_from_config(config, inputs)
                out = generate_live_outputs(
                    queue, td / f"out-{threshold}", domain_config=config,
                    domain_inputs=inputs)
                morning = Path(out["files"]["digest_morning"]).read_text("utf-8")
                dash = json.loads(Path(out["files"]["dashboard_json"]).read_text("utf-8"))
                html = Path(out["files"]["dashboard_html"]).read_text("utf-8")
                seen[threshold] = ([p.action for p in proposals], morning, dash, html)
            self.assertEqual(seen[0.6][0], ["mock_gate_passed"])
            self.assertEqual(seen[0.8][0], ["focus_weak_areas"])
            self.assertIn("mock_gate_passed", seen[0.6][1])
            self.assertIn("focus_weak_areas", seen[0.8][1])
            self.assertNotEqual(seen[0.6][1], seen[0.8][1])
            self.assertEqual(seen[0.6][2]["overview"]["proposals"][0]["action"],
                             "mock_gate_passed")
            self.assertEqual(seen[0.8][2]["overview"]["proposals"][0]["action"],
                             "focus_weak_areas")
            self.assertNotEqual(seen[0.6][3], seen[0.8][3])

    def test_missing_or_invalid_config_does_not_fall_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                propose_from_config(Path(td) / "none.json", {})
            bad = Path(td) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ValueError):
                propose_from_config(bad, {})

    def test_unknown_domain_input_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "c.json"
            self._write_config(config, 0.6)
            with self.assertRaises(ValueError):
                propose_from_config(config, {"no-such-domain": {"ts": TS}})

    def test_display_rows_omit_payload(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "c.json"
            self._write_config(config, 0.8)
            rows = proposals_for_display(propose_from_config(
                config, {"study": {"ts": TS, "mock_score": 0.7}}))
            self.assertEqual(set(rows[0]), {"domain", "action", "rationale",
                                            "priority", "gate"})


if __name__ == "__main__":
    unittest.main()
