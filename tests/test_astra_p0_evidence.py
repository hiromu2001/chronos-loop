"""Astra必須修正 P0-06(証拠の事前固定) / P0-07(旧完了の依存解放) の追加試験。"""
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_large.kernel import Ledger, TwoPhaseRunner, compute_ready, refresh_ready
from agent_large.kernel.ledger import EvidenceRequired, InvalidTransition


class PinnedEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.led = Ledger(str(self.root / "l.db"))
        self.led.create_task("t", "作業", "research")
        self.led.transition("t", "running")

    def write(self, name, body):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return path

    def ev(self, name, body, **kw):
        path = self.root / name
        item = {"path": str(path), "kind": "file", "verified": True,
                "size": len(body), "sha256": hashlib.sha256(body).hexdigest(),
                "task_id": "t", "run_id": "r1", "attempt_no": 1,
                "input_version": "iv", "spec_hash": "sh"}
        item.update(kw)
        return item

    def pin(self, required, attempt_no=1):
        return self.led.pin_run("t", run_id="r1", attempt_no=attempt_no,
                                input_version="iv", spec_hash="sh",
                                required=required)

    def assert_rejected(self, evidence, **kw):
        rev = self.led.revision()
        with self.assertRaises((EvidenceRequired, InvalidTransition)):
            self.led.transition("t", "done", evidence=evidence, **kw)
        self.assertEqual(self.led.get_task("t")["state"], "running")  # done 0件
        self.assertEqual(self.led.revision(), rev)
        self.assertEqual(self.led.list_evidence_records("t"), [])

    def test_done_without_any_pinned_spec_is_refused(self):
        self.write("a.txt", b"abc")
        self.assert_rejected([self.ev("a.txt", b"abc")])

    def test_stale_attempt_evidence_rejected(self):
        self.write("a.txt", b"abc")
        self.pin([{"path": "a.txt", "kind": "file"}], attempt_no=2)
        self.assert_rejected([self.ev("a.txt", b"abc", attempt_no=1)])

    def test_missing_attributes_rejected(self):
        self.write("a.txt", b"abc")
        self.pin([{"path": "a.txt", "kind": "file"}])
        for field in ("task_id", "run_id", "attempt_no", "input_version",
                      "spec_hash"):
            with self.subTest(field=field):
                item = self.ev("a.txt", b"abc")
                del item[field]
                self.assert_rejected([item])

    def test_caller_cannot_override_pinned_expectations(self):
        self.write("a.txt", b"abc")
        self.pin([{"path": "a.txt", "kind": "file"}])
        self.assert_rejected([self.ev("a.txt", b"abc")],
                             expected_input_version="other")
        self.assert_rejected([self.ev("a.txt", b"abc")], attempt_no=9)

    def test_same_name_different_file_does_not_satisfy_required(self):
        self.write("sub/a.txt", b"abc")
        self.pin([{"path": "a.txt", "kind": "file"}])  # 固定は root 直下の a.txt
        self.assert_rejected([self.ev("sub/a.txt", b"abc")])

    def test_missing_required_artifact_rejected_and_one_file_not_reused(self):
        self.write("a.txt", b"abc")
        self.write("b.txt", b"xyz")
        self.pin([{"path": "a.txt", "kind": "file"},
                  {"path": "b.txt", "kind": "file"}])
        self.assert_rejected([self.ev("a.txt", b"abc")])
        self.assert_rejected([self.ev("a.txt", b"abc"), self.ev("a.txt", b"abc")])
        # 安全側更新 (PRE-C02): pin 対応の confirmed 実行記録を実際に作る
        TwoPhaseRunner(self.led).run(
            "t", "iv", lambda: {"ok": True}, spec_hash="sh",
            pin={"run_id": "r1", "input_version": "iv", "spec_hash": "sh",
                 "required": [{"path": "a.txt", "kind": "file"},
                              {"path": "b.txt", "kind": "file"}]})
        done = self.led.transition(
            "t", "done", evidence=[self.ev("a.txt", b"abc"),
                                   self.ev("b.txt", b"xyz")])
        self.assertEqual(done["state"], "done")

    def test_submitter_cannot_weaken_pinned_schema(self):
        body = json.dumps({"score": 5}).encode()
        self.write("r.json", body)
        self.pin([{"path": "r.json", "kind": "json",
                   "schema": {"score": {"type": "number", "min": 0, "max": 1}}}])
        weak = self.ev("r.json", body, kind="json",
                       schema={"score": {"type": "number", "min": 0, "max": 10}})
        self.assert_rejected([weak])

    def test_tampered_stored_artifact_is_not_reused(self):
        self.write("a.txt", b"abc")
        self.pin([{"path": "a.txt", "kind": "file"}])
        stored = Path(self.led.artifact_store) / hashlib.sha256(b"abc").hexdigest()
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_bytes(b"tampered")  # 同じ名前で内容が違う保管物
        self.assert_rejected([self.ev("a.txt", b"abc")])

    def test_generation_change_during_verification_holds_done(self):
        self.write("a.txt", b"abc")
        self.pin([{"path": "a.txt", "kind": "file"}])
        from agent_large.kernel import ledger as ledger_mod
        original = ledger_mod._verify_evidence

        def racing(*args, **kwargs):
            out = original(*args, **kwargs)
            # 検証中に別の試行が固定された (世代交代)
            self.pin([{"path": "a.txt", "kind": "file"}], attempt_no=2)
            return out
        ledger_mod._verify_evidence = racing
        try:
            with self.assertRaises(InvalidTransition):
                self.led.transition("t", "done",
                                    evidence=[self.ev("a.txt", b"abc")])
            self.assertEqual(self.led.get_task("t")["state"], "running")
            self.assertEqual(self.led.list_evidence_records("t"), [])
        finally:
            ledger_mod._verify_evidence = original

    def test_pin_is_immutable_for_same_attempt(self):
        self.pin([{"path": "a.txt", "kind": "file"}])
        self.pin([{"path": "a.txt", "kind": "file"}])  # 同内容は冪等
        with self.assertRaises(InvalidTransition):
            self.pin([{"path": "b.txt", "kind": "file"}])
        with self.assertRaises(ValueError):
            self.led.pin_run("t", run_id="r2", attempt_no=1, input_version="iv",
                             spec_hash="sh", required=[])
        with self.assertRaises(EvidenceRequired):
            self.pin([{"path": "../escape.txt", "kind": "file"}], attempt_no=3)


class LegacyDoneDependencyTest(unittest.TestCase):
    def test_unverified_legacy_done_does_not_release_dependents(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "l.db")
            led = Ledger(db)
            led.create_task("up", "上流")
            led.create_task("down", "下流", depends_on=["up"], state="scheduled")
            # 仕様変更 (Astra第6回追随 C-4): 完了済み・旧未検証のタスクへの pin 登録は
            # Runner 経由でも拒否するため、旧完了の再検証に使う pin・操作は旧完了
            # より前に実行開始時に束縛しておく (完了前の実行 -> 旧完了 の順)。
            from agent_large.kernel import TwoPhaseRunner
            from agent_large.kernel.builtins import register_local_recorder
            from agent_large.kernel.runner import compute_input_version
            runner = TwoPhaseRunner(led)
            effect = register_local_recorder(runner, [])
            iv = compute_input_version("iv")
            out = runner.run("up", "iv", effect, local_only=True, spec_hash="sh",
                             pin={"run_id": "r", "input_version": iv,
                                  "spec_hash": "sh",
                                  "required": [{"path": "a.txt", "kind": "file"}]})
            self.assertEqual(out["status"], "confirmed")
            with led._write_txn() as txn:
                led._append_event(txn, "KRN-01", "task_transition", "up",
                                  payload={"from": "running", "to": "done"})
            conn = sqlite3.connect(db)
            conn.execute("UPDATE tasks SET state='done' WHERE task_id='up'")
            conn.execute(
                "CREATE TABLE legacy_task_flags (task_id TEXT PRIMARY KEY,"
                "flag TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',"
                "updated_at REAL NOT NULL DEFAULT 0)")
            conn.execute("INSERT INTO legacy_task_flags VALUES('up',"
                         "'legacy_unverified','',0)")
            conn.commit()
            conn.close()
            self.assertTrue(led.get_task("up")["legacy_unverified"])
            self.assertEqual(refresh_ready(led), [])
            self.assertEqual(led.get_task("down")["state"], "scheduled")
            self.assertEqual(compute_ready(led.list_tasks()), [])
            # 再検証 (固定した仕様での証拠確認) に合格すると旗が外れ解放される
            body = b"abc"
            (Path(tmp) / "a.txt").write_bytes(body)
            # 安全側更新 (Astra第5回 C-4): 旧版完了の再検証は、対象・実行・試行を
            # 明示する専用手続き (reverify_legacy_done) だけが旗を外す。
            led.reverify_legacy_done("up", [{
                "path": str(Path(tmp) / "a.txt"), "kind": "file",
                "verified": True, "size": 3,
                "sha256": hashlib.sha256(body).hexdigest(), "task_id": "up",
                "run_id": "r", "attempt_no": 1, "input_version": iv,
                "spec_hash": "sh"}], run_id="r", attempt_no=1,
                input_version=iv, spec_hash="sh")
            self.assertFalse(led.get_task("up")["legacy_unverified"])
            self.assertEqual(refresh_ready(led), ["down"])


if __name__ == "__main__":
    unittest.main()
