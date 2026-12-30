"""Astra必須修正 P0-01 / P0-07 / P0-08(ランナー側) の追加試験。架空データのみ。"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.kernel.ledger import KernelError, LeaseRejected, StaleEpochError
from agent_large.kernel.runner import NotApplied, _legacy_key
from agent_large.safety.killswitch import KillSwitch
from agent_large.safety.tokens import ApprovalTokenStore

ROOT = str(Path(__file__).resolve().parents[1])

# intent 確定後・dispatching 確定前に強制終了する子プロセス (Astra 指定の停止地点)
KILL_BEFORE_DISPATCH = r'''
import os, sys
sys.path.insert(0, sys.argv[1])
import tests, tests.lift_child  # 試験専用の経路で外部実行の保留を解く (子プロセス)
from agent_large.kernel import Ledger, TwoPhaseRunner
orig = TwoPhaseRunner._transition
def die(self, key, **kw):
    if kw.get("event_type") == "effect_dispatching":
        os._exit(9)
    return orig(self, key, **kw)
TwoPhaseRunner._transition = die
r = TwoPhaseRunner(Ledger(sys.argv[2]))
r.run("t", dict(v=1), lambda: open(sys.argv[3], "w").write("called"))
'''


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _raise(exc):
    raise exc


class P001OldWriterTest(unittest.TestCase):
    """P0-01: 旧処理を止めた状態で、新世代取得・否定照合・遅延成功・遅延失敗。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.db = str(Path(self.tmp.name) / "l.db")
        self.led = Ledger(self.db, clock=self.clock)
        self.r = TwoPhaseRunner(self.led, clock=self.clock)

    def _start_old(self, late_value):
        """旧処理を effect_fn 内で停止させ、別スレッドで走らせる。"""
        entered, release = threading.Event(), threading.Event()
        calls, out = [], {}
        lease = self.led.acquire_lease("res", "old", 10, now=self.clock())

        def effect():
            calls.append(1)
            entered.set()
            release.wait(10)
            if isinstance(late_value, Exception):
                raise late_value
            return late_value

        def run():
            try:
                out["r"] = self.r.run("t", {"v": 1}, effect, lease=lease)
            except BaseException as exc:  # noqa
                out["exc"] = exc
        th = threading.Thread(target=run)
        th.start()
        self.assertTrue(entered.wait(10))
        return th, release, calls, out

    def test_negative_reconcile_does_not_fail_inflight_and_late_success_fenced(self):
        th, release, calls, out = self._start_old({"ok": True})
        self.clock.t += 100  # 旧リース失効
        new = self.led.acquire_lease("res", "new", 60, now=self.clock())
        self.assertGreater(new.epoch, 1)
        # 否定照合 (bare False / 証明なし) では failed にならない
        rec = self.r.reconcile("t", {"v": 1}, lambda: False, lease=new)
        self.assertFalse(rec["reconciled"])
        self.assertEqual(rec["status"], "dispatching")
        # 別資源のリースでは引き継げない (操作と資源の束縛)
        other = self.led.acquire_lease("other", "new", 60, now=self.clock())
        rec = self.r.reconcile("t", {"v": 1}, lambda: True, lease=other)
        self.assertFalse(rec["reconciled"])
        # 遅延成功: 旧世代は書けない
        release.set()
        th.join(10)
        self.assertIsInstance(out.get("exc"), StaleEpochError)
        row = self.r.get_effect("t", {"v": 1})
        self.assertEqual(row["status"], "dispatching")
        # 新世代が外部の確定で照合 → confirmed 1件
        rec = self.r.reconcile("t", {"v": 1}, lambda: (True, {"id": "x"}),
                               lease=new)
        self.assertEqual(rec["status"], "confirmed")
        self.assertEqual(len(calls), 1)  # 実処理呼出は合計1回
        confirmed = [e for e in self.led.list_events("t")
                     if e["type"] in ("effect_confirmed", "effect_reconciled")]
        self.assertEqual(len(confirmed), 1)
        again = self.r.run("t", {"v": 1}, lambda: calls.append(2))
        self.assertEqual(again["status"], "duplicate_confirmed")
        self.assertEqual(len(calls), 1)

    def test_late_failure_of_old_writer_changes_nothing(self):
        th, release, calls, out = self._start_old(RuntimeError("late boom"))
        self.clock.t += 100
        new = self.led.acquire_lease("res", "new", 60, now=self.clock())
        events_before = len(self.led.list_events())
        release.set()
        th.join(10)
        self.assertIsInstance(out.get("exc"), LeaseRejected)
        self.assertEqual(len(self.led.list_events()), events_before)
        self.assertEqual(self.r.get_effect("t", {"v": 1})["status"], "dispatching")
        # 証明つきの未適用確定だけが failed にできる
        eff = self.r.get_effect("t", {"v": 1})
        # 自己申告 (束縛なし) / 別試行・別世代に束縛した証明は拒否 (P0-01)
        for bad in (NotApplied("original_terminated", "pid-gone"),
                    NotApplied.for_effect("original_terminated", "x",
                                          eff | {"attempts": 9}),
                    NotApplied.for_effect("original_terminated", "x",
                                          eff | {"epoch": 99}),
                    NotApplied.for_effect("original_terminated", "x",
                                          eff | {"lease_resource": "zz"}),
                    NotApplied.for_effect("original_terminated", "x",
                                          eff | {"effect_key": "other"})):
            rec = self.r.reconcile("t", {"v": 1}, lambda bad=bad: bad, lease=new)
            self.assertFalse(rec["reconciled"])
            self.assertEqual(rec["status"], "dispatching")
        # 検証器なし (終了を実体確認できない) では、束縛済みでも未適用にしない
        rec = self.r.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect("original_terminated", "pid-gone", eff),
            lease=new)
        self.assertFalse(rec["reconciled"])
        self.assertEqual(rec["reason"], "proof_unverified")
        # 安全側更新 (P0-01 第4回): 外部操作は元処理の終了確認に加え、
        # 外部側で未適用であることの確認 (external_final_response) が必須。
        verified = TwoPhaseRunner(
            self.led, clock=self.clock,
            proof_verifiers={"original_terminated": lambda p, row: True,
                             "external_final_response": lambda p, row: True})
        rec = verified.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect("original_terminated", "pid-gone", eff),
            lease=new)
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(len(calls), 1)

    def test_not_applied_requires_known_kind_and_local_scope(self):
        with self.assertRaises(ValueError):
            NotApplied("search_result_empty", "ref")
        with self.assertRaises(ValueError):
            NotApplied("local_artifact_absent", "")  # 空の証拠参照は拒否
        op = ("ext", "t", "send", "o1")
        old = self.led.acquire_lease("t", "old", 10, now=self.clock())
        # 外部操作は承認 (gate_action)・元資源・操作仕様が必須 (Astra第5回 C-1)
        store = ApprovalTokenStore(Path(self.tmp.name) / "tokens")
        action = {"action": "send", "destination": "ext", "payload": {"v": 1}}
        token = store.issue_for_action(action, "外部送信", now=self.clock())
        self.r.run("t", {"v": 1}, lambda: _raise(RuntimeError("x")),
                   operation_key=op, lease=old, gate_action=action,
                   approval_store=store, approval_token=token,
                   spec_hash="spec-send-v1")
        self.clock.t += 100
        lease = self.led.acquire_lease("t", "rec", 60, now=self.clock())
        eff = self.r.get_effect("t", {"v": 1}, operation_key=op)
        rec = self.r.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect(
                "local_artifact_absent", "absent-check", eff),
            operation_key=op, lease=lease)
        self.assertFalse(rec["reconciled"])  # 外部操作に成果物不在は流用不可
        self.assertEqual(rec["status"], "unknown")
        # local_only 宣言のない操作・外部応答の検証器なしも未適用にしない
        self.r.run("t2", {"v": 1}, lambda: _raise(RuntimeError("x")), lease=
                   self.led.acquire_lease("t2", "old", 10, now=self.clock()))
        self.clock.t += 100
        l2 = self.led.acquire_lease("t2", "rec", 60, now=self.clock())
        e2 = self.r.get_effect("t2", {"v": 1})
        for kind in ("local_artifact_absent", "external_final_response"):
            rec = self.r.reconcile(
                "t2", {"v": 1},
                lambda kind=kind: NotApplied.for_effect(kind, "r", e2), lease=l2)
            self.assertFalse(rec["reconciled"], kind)
            self.assertEqual(rec["status"], "unknown")

    def test_unknown_stays_unknown_on_bare_negative_and_bad_tristate(self):
        self.r.run("t", {"v": 1}, lambda: _raise(RuntimeError("x")))
        rec = self.r.reconcile("t", {"v": 1}, lambda: False)
        self.assertFalse(rec["reconciled"])
        for bad in ("no", 0, [], {}, (None, {"a": 1}), (False, {"a": 1})):
            with self.assertRaises(TypeError, msg=repr(bad)):
                self.r.reconcile("t", {"v": 1}, lambda bad=bad: bad)
        self.assertEqual(self.r.get_effect("t", {"v": 1})["status"], "unknown")

    def test_attempt_history_append_only_and_retry_limit(self):
        r = TwoPhaseRunner(
            self.led, clock=self.clock, max_attempts=2,
            proof_verifiers={"external_final_response": lambda p, row: True})
        for i in range(2):
            old = self.led.acquire_lease("t", f"w{i}", 10, now=self.clock())
            out = r.run("t", {"v": 1}, lambda: _raise(RuntimeError("x")),
                        lease=old)
            self.assertEqual(out["status"], "unknown")
            self.clock.t += 100
            new = self.led.acquire_lease("t", f"r{i}", 60, now=self.clock())
            eff = r.get_effect("t", {"v": 1})
            rec = r.reconcile(
                "t", {"v": 1},
                lambda i=i, eff=eff: NotApplied.for_effect(
                    "external_final_response", f"r{i}", eff), lease=new)
            self.assertEqual(rec["status"], "failed")
            self.clock.t += 100
        out = r.run("t", {"v": 1}, lambda: {"never": True})
        self.assertEqual(out["status"], "attempts_exhausted")
        hist = r.attempt_history("t", {"v": 1})
        self.assertEqual([h["attempt_no"] for h in hist if h["status"] == "intent"],
                         [1, 2])
        conn = sqlite3.connect(self.db)
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("UPDATE effect_history SET status='x'")
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM effect_history")
        conn.close()

    def test_kill_after_intent_before_dispatching(self):
        """Astra指定: intent確定後・dispatching確定前の強制終了を3回以上反復。
        各回 再実行0・照合で回復 (毎回新しい台帳で独立に実測する)。"""
        for n in range(3):
            with self.subTest(round=n):
                db = str(Path(self.tmp.name) / f"kill{n}.db")
                marker = str(Path(self.tmp.name) / f"called{n}")
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", KILL_BEFORE_DISPATCH, ROOT, db,
                     marker], capture_output=True, timeout=60)
                self.assertEqual(proc.returncode, 9,
                                 proc.stderr.decode()[-400:])
                self.assertFalse(os.path.exists(marker))  # 実処理は未呼出
                led = Ledger(db)
                runner = TwoPhaseRunner(led)
                row = runner.get_effect("t", {"v": 1})
                self.assertEqual(row["status"], "intent")  # dispatching 前
                calls = []
                out = runner.run("t", {"v": 1}, lambda: calls.append(1))
                self.assertEqual(out["status"], "needs_reconcile")
                self.assertEqual(calls, [])
                rec = runner.reconcile("t", {"v": 1}, lambda: False)
                self.assertEqual(rec["status"], "failed")
                retry = runner.run("t", {"v": 1},
                                   lambda: calls.append(1) or {"ok": 1})
                self.assertEqual(retry["status"], "confirmed")
                self.assertEqual(calls, [1])
        self.assertTrue(led.verify_chain()["ok"])


class P008RunnerStopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.led = Ledger(str(self.root / "l.db"))
        self.ks = KillSwitch(self.root / "stop")
        self.r = TwoPhaseRunner(self.led, killswitch=self.ks)

    def test_stopped_before_intent_no_effect_row(self):
        self.ks.trip("global", reason="test")
        calls = []
        out = self.r.run("t", {"v": 1}, lambda: calls.append(1))
        self.assertEqual(out["status"], "stopped")
        self.assertEqual(calls, [])
        self.assertEqual(self.r.list_effects(), [])

    def test_null_and_corrupt_stop_files_stop(self):
        (self.root / "stop").mkdir()
        for body in ("null", "[]", "42", "{broken", '"x"'):
            (self.root / "stop" / "DISABLED").write_text(body)
            calls = []
            out = self.r.run("t", {"v": body}, lambda: calls.append(1))
            self.assertEqual(out["status"], "stopped", body)
            self.assertEqual(calls, [], body)

    def test_stop_between_intent_and_dispatching_and_before_call(self):
        calls = []
        state = {"n": 0}

        def stopped_on_nth(n):
            def fn(domain="", skill=""):
                state["n"] += 1
                return "stop!" if state["n"] >= n else ""
            return fn
        # 3回目の確認 = 実行直前
        self.r._stopped = stopped_on_nth(3)
        out = self.r.run("t", {"v": 1}, lambda: calls.append(1))
        self.assertEqual(out["status"], "stopped")
        self.assertEqual(calls, [])
        self.assertEqual(self.r.get_effect("t", {"v": 1})["status"], "failed")
        # 2回目の確認 = intent 確定後・dispatching 前
        state["n"] = 0
        self.r._stopped = stopped_on_nth(2)
        out = self.r.run("t2", {"v": 1}, lambda: calls.append(1))
        self.assertEqual(out["status"], "stopped")
        self.assertEqual(calls, [])
        self.assertEqual(self.r.get_effect("t2", {"v": 1})["status"], "failed")


class P007LegacyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "l.db")

    def test_external_operation_requires_explicit_operation_id(self):
        r = TwoPhaseRunner(Ledger(self.db))
        calls = []
        out = r.run("t", {"v": 1}, lambda: calls.append(1), external_effect=True)
        self.assertNotEqual(out["status"], "confirmed")
        out = r.run("t", {"v": 1}, lambda: calls.append(1),
                    gate_action={"action": "read_only_probe"})
        self.assertNotEqual(out["status"], "confirmed")
        self.assertEqual(calls, [])

    def _legacy_row(self, db, payload, status):
        from agent_large.contracts.input_version import legacy_input_version
        Ledger(db)
        old = legacy_input_version(payload)
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO effects(effect_key,task_id,input_version,status,"
            "result,attempts,epoch,created_at,updated_at,version,protocol)"
            " VALUES(?,?,?,?,?,1,0,1,1,0,1)",
            (_legacy_key("t", old), "t", old, status,
             '{"ok": 1}' if status == "confirmed" else None))
        conn.commit()
        conn.close()

    def test_migrated_legacy_confirmed_and_unknown_are_not_rerun(self):
        from agent_large.migration import migrate_ledger
        payload = {"a": 1, "owner_id": "w1"}  # 旧版と新版でハッシュが異なる入力
        for status in ("confirmed", "unknown", "intent", "failed"):
            with self.subTest(status=status):
                db = str(Path(self.tmp.name) / f"{status}.db")
                self._legacy_row(db, payload, status)
                for _ in range(2):  # 移行2回
                    migrate_ledger(db, legacy_payloads=[payload])
                runner = TwoPhaseRunner(Ledger(db))
                calls = []
                out = runner.run("t", payload, lambda: calls.append(1) or {"n": 1})
                if status == "failed":
                    self.assertEqual(out["status"], "confirmed")
                    self.assertEqual(out["attempts"], 2)
                else:
                    self.assertEqual(
                        out["status"],
                        "duplicate_confirmed" if status == "confirmed"
                        else "needs_reconcile")
                    self.assertEqual(calls, [])  # 確定済み・未確定の再呼出0件

    def test_restore_to_other_path_keeps_unresolved(self):
        from agent_large.migration import migrate_ledger
        payload = {"a": 2, "retry_count": 3}
        self._legacy_row(self.db, payload, "unknown")
        migrate_ledger(self.db, legacy_payloads=[payload])
        restored = str(Path(self.tmp.name) / "restored" / "l.db")
        os.makedirs(os.path.dirname(restored))
        src, dst = sqlite3.connect(self.db), sqlite3.connect(restored)
        src.backup(dst)
        src.close()
        dst.close()
        calls = []
        out = TwoPhaseRunner(Ledger(restored)).run(
            "t", payload, lambda: calls.append(1))
        self.assertEqual(out["status"], "needs_reconcile")
        self.assertEqual(calls, [])

    def test_many_to_one_and_held_legacy_hold_instead_of_new_operation(self):
        Ledger(self.db)
        conn = sqlite3.connect(self.db)
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS legacy_version_map ("
            "legacy_hash TEXT PRIMARY KEY, input_version TEXT,"
            "status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',"
            "updated_at REAL NOT NULL DEFAULT 0);")
        conn.execute("INSERT INTO legacy_version_map VALUES('h1','V','mapped','',0)")
        conn.execute("INSERT INTO legacy_version_map VALUES('h2','V','mapped','',0)")
        for h in ("h1", "h2"):
            conn.execute(
                "INSERT INTO effects(effect_key,task_id,input_version,status,"
                "attempts,epoch,created_at,updated_at,version,protocol) "
                "VALUES(?,?,?,'confirmed',1,0,1,1,0,1)",
                (_legacy_key("t", h), "t", h))
        conn.commit()
        conn.close()
        runner = TwoPhaseRunner(Ledger(self.db))
        calls = []
        with self.assertRaises(KernelError):
            runner.run("t", "V", lambda: calls.append(1))
        self.assertEqual(calls, [])
        # 保留 (対応不能) の旧版が同じタスクにある場合も新規操作にしない
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO legacy_version_map VALUES('h3',NULL,'held','x',0)")
        conn.execute(
            "INSERT INTO effects(effect_key,task_id,input_version,status,"
            "attempts,epoch,created_at,updated_at,version,protocol) "
            "VALUES(?,?,?,'unknown',1,0,1,1,0,1)",
            (_legacy_key("t9", "h3"), "t9", "h3"))
        conn.commit()
        conn.close()
        with self.assertRaises(KernelError):
            runner.run("t9", "brand-new-version", lambda: calls.append(1))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
