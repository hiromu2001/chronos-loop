"""統合・障害試験 (レビュー §11): 7分野×3入力版、競合、強制終了6地点×3、ロールバック。
架空データのみ。本番状態には触れない。"""
from agent_large.kernel.runner import NotApplied
import os, signal, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_large.domains import all_adapters
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.kernel.ledger import LeaseRejected

TS = 1_700_000_000.0
DOMAIN_INPUTS = {
    "research": [{"ts": TS, "score": 0.5, "rank": 500, "total_teams": 1000},
               {"ts": TS, "rank": 50, "total_teams": 1000},
               {"ts": TS, "candidate_verified": True}],
    "study": [{"ts": TS, "planned_units": 10, "completed_units": 5},
              {"ts": TS, "planned_units": 10, "completed_units": 10},
              {"ts": TS, "completed_units": 0, "total_units": 100}],
    "routine": [{"ts": TS, "amount": 80, "secondary": 20},
             {"ts": TS, "amount": 120, "secondary": 30},
             {"ts": TS, "metric_a": 82.0, "planned_a": 80.0}],
    "schedule": [{"ts": TS, "window": [TS, TS + 7200]},
                 {"ts": TS, "window": [TS, TS + 3600]},
                 {"ts": TS}],
    "dev": [{"ts": TS, "backlog": [{"id": "a", "impact": 5, "effort": 1}]},
                     {"ts": TS, "backlog": []},
                     {"ts": TS}],
    "hobby": [{"ts": TS, "offers": [{"id": "x", "base_price": 100, "fees": [10]}]},
              {"ts": TS, "offers": []},
              {"ts": TS}],
    "career": [{"ts": TS, "current": {"cloud": 3}, "target": {"cloud": 5}},
               {"ts": TS, "current": {}, "target": {}},
               {"ts": TS}],
}

class TestSevenDomainsThreeVersions(unittest.TestCase):
    def test_21_scenarios(self):
        adapters = all_adapters()
        self.assertEqual(set(adapters), set(DOMAIN_INPUTS))
        count = 0
        for domain, inputs in DOMAIN_INPUTS.items():
            self.assertEqual(len(inputs), 3)
            for raw in inputs:
                obs = adapters[domain].normalize(dict(raw))
                proposals = adapters[domain].propose(obs)
                self.assertIsInstance(proposals, list)
                for p in proposals:
                    gate = adapters[domain].gate_for(p.action)
                    self.assertIn(gate.decision, ("ALLOW", "HOLD_FOR_USER_GATE", "HARD_DENY"))
                count += 1
        self.assertEqual(count, 21)

class TestConcurrency(unittest.TestCase):
    def test_same_operation_4_workers_100_rounds_one_winner(self):
        with tempfile.TemporaryDirectory() as td:
            led = Ledger(str(Path(td) / "db.sqlite"))
            for round_no in range(100):
                resource = f"res-{round_no}"
                winners, lock = [], threading.Lock()
                def attempt(i):
                    try:
                        lease = led.acquire_lease(resource, f"w{i}", 60)
                        with lock:
                            winners.append(lease)
                    except LeaseRejected:
                        pass
                threads = [threading.Thread(target=attempt, args=(i,)) for i in range(4)]
                [t.start() for t in threads]; [t.join() for t in threads]
                self.assertEqual(len(winners), 1, f"round {round_no}")
            self.assertTrue(led.verify_chain()["ok"])

    def test_400_independent_operations_no_loss(self):
        with tempfile.TemporaryDirectory() as td:
            led = Ledger(str(Path(td) / "db.sqlite"))
            runner = TwoPhaseRunner(led)
            calls = []
            for i in range(400):
                result = runner.run(f"task-{i}", {"i": i},
                                    lambda i=i: calls.append(i) or {"ok": i})
                self.assertEqual(result["status"], "confirmed")
            self.assertEqual(len(calls), 400)
            # 再実行は全て重複として効果を呼ばない
            for i in range(400):
                result = runner.run(f"task-{i}", {"i": i},
                                    lambda: (_ for _ in ()).throw(AssertionError("再実行")))
                self.assertEqual(result["status"], "duplicate_confirmed")
            self.assertTrue(led.verify_chain()["ok"])

KILL_CHILD = r'''
import os, signal, sys
sys.path.insert(0, sys.argv[1])
import unittest, tests, tests.lift_child  # 試験専用の経路で外部実行の保留を解く (子プロセス)
from pathlib import Path
from agent_large.kernel import Ledger, TwoPhaseRunner
point, db, marker = sys.argv[2], sys.argv[3], Path(sys.argv[4])
led = Ledger(db); runner = TwoPhaseRunner(led)
def kill():
    os.kill(os.getpid(), signal.SIGKILL)
if point == "intent":
    # intent記録後に死ぬ: effect内でmarkerを書かず死ぬ代わりに例外経路ではなく強制終了
    lease = led.acquire_lease("t", "worker", 60)
    runner.run("t", {"v": 1}, lambda: kill(), lease=lease)
elif point == "effect_received":
    def eff():
        marker.write_text("received")
        kill()
    lease = led.acquire_lease("t", "worker", 60)
    runner.run("t", {"v": 1}, eff, lease=lease)
elif point == "confirmed":
    lease = led.acquire_lease("t", "worker", 60)
    runner.run("t", {"v": 1}, lambda: {"ok": 1}, lease=lease)
    kill()
elif point == "started":
    # 実行開始記録後: 開始印を書いてから死ぬ（受領印なし＝成否不明）
    def eff_started():
        marker.with_suffix(".started").write_text("started")
        kill()
    lease = led.acquire_lease("t", "worker", 60)
    runner.run("t", {"v": 1}, eff_started, lease=lease)
elif point == "evidence_saved":
    # 証拠保存後・台帳確定前: 成果物ファイルとそのshaを保存して死ぬ
    import hashlib, json
    def eff_evidence():
        data = b"artifact-body"
        marker.write_bytes(data)
        marker.with_suffix(".sha").write_text(hashlib.sha256(data).hexdigest())
        kill()
    lease = led.acquire_lease("t", "worker", 60)
    runner.run("t", {"v": 1}, eff_evidence, lease=lease)
elif point == "projection":
    # 投影後: 確定＋work-queue投影を書いてから死ぬ
    led.create_task("t", "task t", domain="dev")
    runner.run("t", {"v": 1}, lambda: {"ok": 1})
    led.write_projection(str(marker))
    kill()
'''

class TestKillRecovery(unittest.TestCase):
    def test_kill_points_no_dangerous_rerun(self):
        ops_dir = str(Path(__file__).resolve().parents[1])
        for point in ("intent", "effect_received", "confirmed"):
            for trial in range(3):
                with tempfile.TemporaryDirectory() as td:
                    db = str(Path(td) / "db.sqlite"); marker = Path(td) / "marker"
                    proc = subprocess.run(
                        [sys.executable, "-B", "-c", KILL_CHILD, ops_dir, point, db, str(marker)],
                        capture_output=True, timeout=60)
                    self.assertEqual(proc.returncode, -signal.SIGKILL)
                    # 子プロセスはSIGKILL済み (subprocess.run が終了を確認)。その確認を
                    # 元処理の終了検証器とする (P0-01: 検証器なしでは未適用にしない)。
                    led = Ledger(db)
                    runner = TwoPhaseRunner(led, proof_verifiers={
                        "original_terminated": lambda p, row: True,
                        "external_final_response": lambda p, row: not marker.exists()})
                    calls = []
                    result = runner.run("t", {"v": 1},
                                        lambda: calls.append(1) or {"ok": 2})
                    if point == "confirmed":
                        self.assertEqual(result["status"], "duplicate_confirmed")
                        self.assertEqual(calls, [])
                    else:
                        # 成否不明は再実行せず照合要求になる
                        self.assertIn(result["status"], ("needs_reconcile", "unknown"))
                        self.assertEqual(calls, [])
                        # 回復担当が新しいリースで引き継いで照合する (R02)
                        # 強制終了した元の保持者のリース期限後に引き継ぐ (P0-01)
                        eff = runner.get_effect("t", {"v": 1})
                        rec = runner.reconcile(
                            "t", {"v": 1}, lambda: (True if marker.exists() else
                                 NotApplied.for_effect(
                                     "original_terminated", "sigkill", eff)),
                            lease=led.acquire_lease(
                                "t", "recovery", 60, now=time.time() + 120))
                        self.assertIn(rec["status"], ("confirmed", "failed"))
                    self.assertTrue(led.verify_chain()["ok"])

class TestKillRecoveryRemainingPoints(unittest.TestCase):
    """レビュー §11-5 残り3地点: 実行開始記録後 / 証拠保存後 / 投影後。各3回。"""

    def _run_child(self, point, td):
        ops_dir = str(Path(__file__).resolve().parents[1])
        db = str(Path(td) / "db.sqlite"); marker = Path(td) / "marker"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", KILL_CHILD, ops_dir, point, db, str(marker)],
            capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, -signal.SIGKILL, proc.stderr.decode()[-500:])
        return db, marker

    def test_started_kill_needs_reconcile_no_rerun(self):
        for _ in range(3):
            with tempfile.TemporaryDirectory() as td:
                db, marker = self._run_child("started", td)
                self.assertTrue(marker.with_suffix(".started").exists())
                self.assertFalse(marker.exists())  # 受領印なし
                # 子プロセスはSIGKILL済み (subprocess.run が終了を確認)。その確認を
                # 元処理の終了検証器とする (P0-01: 検証器なしでは未適用にしない)。
                led = Ledger(db)
                runner = TwoPhaseRunner(led, proof_verifiers={
                    "original_terminated": lambda p, row: True,
                    "external_final_response": lambda p, row: not marker.exists()})
                calls = []
                result = runner.run("t", {"v": 1}, lambda: calls.append(1) or {"ok": 2})
                self.assertEqual(result["status"], "needs_reconcile")
                self.assertEqual(calls, [])  # 危険な再実行0
                eff = runner.get_effect("t", {"v": 1})
                recovery = led.acquire_lease("t", "recovery", 60,
                                             now=time.time() + 120)
                rec = runner.reconcile(
                    "t", {"v": 1},
                    lambda: (True if marker.exists() else
                             NotApplied.for_effect(
                                 "original_terminated", "sigkill", eff)),
                    lease=recovery)
                self.assertEqual(rec["status"], "failed")  # 未受領が確定→再試行可能
                # 再試行も元の資源の有効な新世代のリースが必須 (P0-01)
                retry = runner.run("t", {"v": 1}, lambda: {"ok": 3},
                                   lease=recovery)
                self.assertEqual(retry["status"], "confirmed")
                self.assertTrue(led.verify_chain()["ok"])

    def test_evidence_saved_kill_reverify_then_confirm_no_rerun(self):
        import hashlib
        for _ in range(3):
            with tempfile.TemporaryDirectory() as td:
                db, marker = self._run_child("evidence_saved", td)
                # 子プロセスはSIGKILL済み (subprocess.run が終了を確認)。その確認を
                # 元処理の終了検証器とする (P0-01: 検証器なしでは未適用にしない)。
                led = Ledger(db)
                runner = TwoPhaseRunner(led, proof_verifiers={
                    "original_terminated": lambda p, row: True,
                    "external_final_response": lambda p, row: not marker.exists()})
                calls = []
                result = runner.run("t", {"v": 1}, lambda: calls.append(1) or {"ok": 2})
                self.assertEqual(result["status"], "needs_reconcile")
                self.assertEqual(calls, [])
                # 保存済み成果を再検証（sha一致）してから照合確定する
                def check():
                    if not marker.exists():
                        return NotApplied.for_effect(
                            "original_terminated", "sigkill",
                            runner.get_effect("t", {"v": 1}))
                    digest = hashlib.sha256(marker.read_bytes()).hexdigest()
                    return (digest == marker.with_suffix(".sha").read_text(),
                            {"evidence_sha256": digest})
                rec = runner.reconcile(
                    "t", {"v": 1}, check,
                    lease=led.acquire_lease("t", "recovery", 60,
                                            now=time.time() + 120))
                self.assertEqual(rec["status"], "confirmed")
                self.assertEqual(rec["result"]["evidence_sha256"],
                                 marker.with_suffix(".sha").read_text())
                again = runner.run("t", {"v": 1},
                                   lambda: (_ for _ in ()).throw(AssertionError("再実行")))
                self.assertEqual(again["status"], "duplicate_confirmed")
                self.assertTrue(led.verify_chain()["ok"])

    def test_projection_kill_reuse_confirmed_and_projection_intact(self):
        for _ in range(3):
            with tempfile.TemporaryDirectory() as td:
                db, marker = self._run_child("projection", td)
                # 子プロセスはSIGKILL済み (subprocess.run が終了を確認)。その確認を
                # 元処理の終了検証器とする (P0-01: 検証器なしでは未適用にしない)。
                led = Ledger(db)
                runner = TwoPhaseRunner(led, proof_verifiers={
                    "original_terminated": lambda p, row: True,
                    "external_final_response": lambda p, row: not marker.exists()})
                self.assertTrue(led.verify_projection(str(marker)))
                calls = []
                result = runner.run("t", {"v": 1}, lambda: calls.append(1) or {"ok": 2})
                self.assertEqual(result["status"], "duplicate_confirmed")
                self.assertEqual(calls, [])
                self.assertTrue(led.verify_chain()["ok"])


class TestFaultInjection(unittest.TestCase):
    """統合・障害拡充: 改竄検出・失効フェンシング・同時遷移・停止スイッチ連動。"""

    def test_event_tamper_detected_by_chain(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "db.sqlite")
            led = Ledger(db)
            led.create_task("a", "task a", domain="dev")
            led.transition("a", "running")
            self.assertTrue(led.verify_chain()["ok"])
            conn = sqlite3.connect(db)
            conn.execute("UPDATE events SET payload='{\"state\":\"done\"}' WHERE seq=1")
            conn.commit(); conn.close()
            verdict = led.verify_chain()
            self.assertFalse(verdict["ok"])
            self.assertEqual(verdict["bad_seq"], 1)

    def test_expired_lease_write_rejected_change_zero(self):
        with tempfile.TemporaryDirectory() as td:
            led = Ledger(str(Path(td) / "db.sqlite"))
            led.create_task("a", "task a", domain="dev")
            lease = led.acquire_lease("r", "w1", 0.05)
            import time as _time; _time.sleep(0.08)
            before = led.revision()
            with self.assertRaises(LeaseRejected):
                led.transition("a", "running", lease=lease)
            self.assertEqual(led.revision(), before)  # 変更0
            self.assertEqual(led.get_task("a")["state"], "ready")
            # 失効後は他者が取得でき、旧世代は依然拒否される
            lease2 = led.acquire_lease("r", "w2", 60)
            self.assertGreater(lease2.epoch, lease.epoch)
            with self.assertRaises(LeaseRejected):
                led.validate_lease(lease)

    def test_concurrent_transition_exactly_one_state_wins(self):
        with tempfile.TemporaryDirectory() as td:
            led = Ledger(str(Path(td) / "db.sqlite"))
            led.create_task("a", "task a", domain="dev")
            outcomes, lock = [], threading.Lock()
            def attempt(target):
                try:
                    led.transition("a", target)
                    with lock: outcomes.append(("ok", target))
                except Exception as exc:  # InvalidTransition 等
                    with lock: outcomes.append(("err", type(exc).__name__))
            threads = [threading.Thread(target=attempt, args=(t,))
                       for t in ("running", "held", "scheduled", "failed")]
            [t.start() for t in threads]; [t.join() for t in threads]
            final = led.get_task("a")["state"]
            self.assertIn(final, ("running", "held", "scheduled", "failed"))
            self.assertTrue(led.verify_chain()["ok"])
            # 遷移イベントは最終状態と矛盾しない（連鎖内の to が全て許可遷移）
            tos = [e["payload"].get("to") for e in led.list_events("a")
                   if e["type"] == "task_transition"]
            self.assertEqual(tos[-1], final)

    def test_killswitch_domain_blocks_dashboard_and_digest_headline(self):
        from agent_large.safety import KillSwitch
        from agent_large.ui import TaskItem, build_dashboard, build_digest
        with tempfile.TemporaryDirectory() as td:
            ks = KillSwitch(td)
            ks.trip_domain_on_failure("research", "模擬障害")
            ok, _reason = ks.check(domain="research")
            self.assertFalse(ok)
            disabled = [s["name"] for s in ks.status() if s["scope"] == "domain"]
            dash = build_dashboard(
                tasks=[TaskItem("t1", "research", "探索", "running")],
                disabled_domains=disabled)
            text = build_digest(dash, "morning", "12/30")
            self.assertIn("停止中", text.splitlines()[1])  # 結論行が最上段
            ks.clear("domain", "research", expected_generation=ks.generation())
            ok, _ = ks.check(domain="research")
            self.assertTrue(ok)

    def test_wal_reopen_preserves_confirmed_effect(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "db.sqlite")
            runner = TwoPhaseRunner(Ledger(db))
            self.assertEqual(runner.run("t", {"v": 1}, lambda: {"ok": 1})["status"],
                             "confirmed")
            # 別インスタンス（再起動相当）でも重複実行しない
            runner2 = TwoPhaseRunner(Ledger(db))
            result = runner2.run("t", {"v": 1},
                                 lambda: (_ for _ in ()).throw(AssertionError("再実行")))
            self.assertEqual(result["status"], "duplicate_confirmed")


class TestRollbackSuite(unittest.TestCase):
    def test_projection_regen_and_old_lease_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            led = Ledger(str(Path(td) / "db.sqlite"))
            led.create_task("a", "task a", domain="dev")
            proj = Path(td) / "work-queue.md"
            led.write_projection(str(proj))
            first = proj.read_bytes()
            proj.write_bytes(b"corrupted")
            self.assertFalse(led.verify_projection(str(proj)))
            led.write_projection(str(proj))  # ロールバック=再生成
            self.assertEqual(proj.read_bytes(), first)
            lease = led.acquire_lease("r", "w1", 60)
            led.release_lease(lease)
            lease2 = led.acquire_lease("r", "w2", 60)
            self.assertGreater(lease2.epoch, lease.epoch)
            with self.assertRaises(LeaseRejected):
                led.validate_lease(lease)  # 旧トークン拒否
            self.assertTrue(led.validate_lease(lease2))

if __name__ == "__main__":
    unittest.main()
