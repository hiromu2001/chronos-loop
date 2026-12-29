"""Chronos-Loop R01-R04 回帰試験 (受け入れ T01-T10 の拡張)。

架空データ・一時ディレクトリのみ。外部送信・課金・公開はしない。
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_large.contracts.types import canonical  # noqa: E402
from agent_large.kernel import (  # noqa: E402
    DefinitiveFailure, EvidenceRequired, KernelError, LeaseRejected, Ledger,
    TwoPhaseRunner,
)
from agent_large.kernel.runner import _legacy_key  # noqa: E402
from agent_large.verify import EvidenceSpec, EvidenceVerifier, validate_schema  # noqa: E402


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.t = [100.0]
        self.db = Ledger(str(self.root / "db.sqlite"), clock=lambda: self.t[0])
        self.r = TwoPhaseRunner(self.db, clock=lambda: self.t[0])
        self.db.create_task("x", "集計", "research")
        self.calls = []

    def work(self):
        self.calls.append("work")
        return {"id": "ok"}

    def late_after_reconcile(self, late):
        """実行中に新リースで照合確定させ、その後 late() の結果で戻る。"""
        old = self.db.acquire_lease("x", "old", 1)
        seen = []

        def delayed():
            self.t[0] += 2
            new = self.db.acquire_lease("x", "new", 60)
            rec = self.r.reconcile("x", "v", lambda: (True, {"id": "ok"}),
                                   lease=new)
            seen.append((rec["status"], self.db.revision()))
            return late()

        try:
            self.r.run("x", "v", delayed, lease=old)
        except LeaseRejected:
            pass
        row = self.r.get_effect("x", "v")
        self.assertEqual(row["status"], "confirmed")
        self.assertEqual(row["result"], {"id": "ok"})
        self.assertEqual(seen, [("confirmed", self.db.revision())])


class TestR01LateWriter(Case):
    def test_late_success_does_not_overwrite(self):
        self.late_after_reconcile(lambda: {"id": "late"})

    def test_late_definitive_failure_does_not_overwrite(self):
        def late():
            raise DefinitiveFailure("not applied")
        self.late_after_reconcile(late)

    def test_late_non_jsonable_does_not_overwrite(self):
        self.late_after_reconcile(lambda: object())

    def test_late_nan_result_does_not_overwrite(self):
        self.late_after_reconcile(lambda: {"score": float("nan")})

    def test_keyboard_interrupt_propagates_and_holds_unknown(self):
        def interrupt():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.r.run("x", "v", interrupt)
        self.assertEqual(self.r.get_effect("x", "v")["status"], "unknown")
        self.assertEqual(self.r.run("x", "v", self.work)["status"],
                         "needs_reconcile")
        self.assertEqual(self.calls, [])


class TestR02Reconcile(Case):
    def unknown(self):
        self.r.run("x", "v", lambda: (_ for _ in ()).throw(TimeoutError()))

    def test_invalid_check_values_never_failed(self):
        self.unknown()
        for bad in ("false", [], 0, 1, (True,), ["x"], (1, None)):
            with self.subTest(bad=bad):
                with self.assertRaises(TypeError):
                    self.r.reconcile("x", "v", lambda bad=bad: bad)
                self.assertEqual(self.r.get_effect("x", "v")["status"],
                                 "unknown")

    def test_none_check_is_unknown_not_failed(self):
        self.unknown()
        rec = self.r.reconcile("x", "v", lambda: None)
        self.assertEqual(rec["status"], "unknown")
        self.assertFalse(rec["reconciled"])
        self.assertEqual(self.r.run("x", "v", self.work)["status"],
                         "needs_reconcile")
        self.assertEqual(self.calls, [])

    def test_check_exception_propagates_unchanged(self):
        self.unknown()
        rev = self.db.revision()
        with self.assertRaises(RuntimeError):
            self.r.reconcile(
                "x", "v", lambda: (_ for _ in ()).throw(RuntimeError("照会不能")))
        self.assertEqual(self.r.get_effect("x", "v")["status"], "unknown")
        self.assertEqual(self.db.revision(), rev)

    def test_dispatching_reconcile_held_without_recovery_lease(self):
        seen = {}

        def pending():
            rec = self.r.reconcile(
                "x", "v", lambda: seen.setdefault("checked", True) or False)
            seen["rec"] = (rec["status"], rec["reconciled"])
            seen["rerun"] = self.r.run("x", "v", self.work)["status"]
            return {"id": "ok"}

        self.r.run("x", "v", pending)
        self.assertEqual(seen["rec"], ("dispatching", False))
        self.assertNotIn("checked", seen)  # 実行中は照会結果で失敗にしない
        self.assertEqual(seen["rerun"], "needs_reconcile")
        self.assertEqual(self.calls, [])

    def test_failed_retry_is_new_attempt_with_history(self):
        self.unknown()
        self.r.reconcile("x", "v", lambda: False)
        retry = self.r.run("x", "v", self.work)
        self.assertEqual(retry["status"], "confirmed")
        self.assertEqual(retry["attempts"], 2)
        types = [e["type"] for e in self.db.list_events("x")]
        self.assertEqual(types.count("effect_intent"), 2)
        self.assertEqual(types.count("effect_confirmed"), 1)


class TestR03Identity(Case):
    def test_distinct_operation_same_input_both_run(self):
        for op in ("op-a", "op-b"):
            self.r.run("x", {"seed": 1}, self.work,
                       operation_key=("local", "x", op, "occ-1"))
        self.assertEqual(self.calls, ["work", "work"])

    def test_same_operation_key_different_input_conflicts(self):
        key = ("local", "x", "op", "occ-1")
        self.r.run("x", {"seed": 1}, self.work, operation_key=key)
        with self.assertRaises(KernelError):
            self.r.run("x", {"seed": 2}, self.work, operation_key=key)
        self.assertEqual(self.calls, ["work"])

    def test_domain_step_distinguish_and_spec_change_does_not_reissue(self):
        self.r.run("x", {"seed": 1}, self.work, domain="research", step="a",
                   spec={"threshold": 1})
        again = self.r.run("x", {"seed": 1}, self.work, domain="research",
                           step="a", spec={"threshold": 2})
        self.assertEqual(again["status"], "duplicate_confirmed")
        self.r.run("x", {"seed": 1}, self.work, domain="research", step="b")
        self.assertEqual(self.calls, ["work", "work"])

    def test_legacy_db_intent_migrates_and_reconciles(self):
        path = self.root / "legacy.sqlite"
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE tasks (task_id TEXT PRIMARY KEY, title TEXT NOT NULL,
              domain TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
              depends_on TEXT NOT NULL DEFAULT '[]', deadline REAL,
              expected_value REAL NOT NULL DEFAULT 1.0,
              burden_reduction REAL NOT NULL DEFAULT 1.0,
              cost REAL NOT NULL DEFAULT 1.0,
              payload TEXT NOT NULL DEFAULT '{}',
              created_at REAL NOT NULL, updated_at REAL NOT NULL,
              revision INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE effects (effect_key TEXT PRIMARY KEY,
              task_id TEXT NOT NULL, input_version TEXT NOT NULL,
              status TEXT NOT NULL, result TEXT,
              attempts INTEGER NOT NULL DEFAULT 0,
              epoch INTEGER NOT NULL DEFAULT 0,
              created_at REAL NOT NULL, updated_at REAL NOT NULL);
        """)
        conn.execute("INSERT INTO tasks(task_id,title,state,created_at,"
                     "updated_at) VALUES('x','旧','running',1,1)")
        conn.execute("INSERT INTO effects VALUES(?,?,?,'intent',NULL,1,0,1,1)",
                     (_legacy_key("x", "v"), "x", "v"))
        conn.commit(); conn.close()
        led = Ledger(str(path), clock=lambda: self.t[0])  # 移行が走る
        runner = TwoPhaseRunner(led, clock=lambda: self.t[0])
        # 旧 intent は送信済みの可能性がある: 再実行せず照合で確定する
        self.assertEqual(runner.run("x", "v", self.work)["status"],
                         "needs_reconcile")
        self.assertEqual(self.calls, [])
        rec = runner.reconcile("x", "v", lambda: (True, {"id": "ok"}))
        self.assertEqual(rec["status"], "confirmed")
        self.assertEqual(rec["protocol"], 1)


class TestR04Evidence(Case):
    def proof(self, name="proof.txt", body=b"abc", **kw):
        path = self.root / name
        path.write_bytes(body)
        ev = {"path": str(path), "kind": "file", "verified": True,
              "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        ev.update(kw)
        return [ev]

    def reject(self, evidence, **kw):
        if self.db.get_task("x")["state"] != "running":
            self.db.transition("x", "running")
        rev = self.db.revision()
        with self.assertRaises(EvidenceRequired):
            self.db.transition("x", "done", evidence=evidence, **kw)
        self.assertEqual(self.db.get_task("x")["state"], "running")
        self.assertEqual(self.db.revision(), rev)
        self.assertEqual(self.db.list_evidence_records("x"), [])

    def test_valid_evidence_done_once_and_recorded(self):
        self.db.transition("x", "running")
        done = self.db.transition("x", "done", evidence=self.proof(),
                                  expected_input_version=None)
        self.assertEqual(done["state"], "done")
        records = self.db.list_evidence_records("x")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["verdict"], "verified")
        self.assertEqual(records[0]["bytes"], 3)
        # 元ファイルを変えても保管済み成果物は検証した内容のまま
        (self.root / "proof.txt").write_bytes(b"changed!")
        self.assertEqual(Path(records[0]["artifact_ref"]).read_bytes(), b"abc")
        rev = self.db.revision()
        self.db.transition("x", "done")  # 再要求はイベント追加なし
        self.assertEqual(self.db.revision(), rev)

    def test_rejects_empty_changed_other_task_outside_and_mixed(self):
        self.reject(self.proof(body=b""))
        good = self.proof()
        (self.root / "proof.txt").write_bytes(b"abd")  # 1バイト変更
        self.reject(good)
        self.reject(self.proof(task_id="other"))
        outside = Path(self.tmp.name).parent / "outside-proof.txt"
        outside.write_bytes(b"abc")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        ev = self.proof()
        ev[0]["path"] = str(outside)
        self.reject(ev)
        mixed = self.proof() + self.proof(name="bad.txt", verified=False)
        self.reject(mixed)

    def test_evidence_spec_required_and_binding(self):
        self.db.create_task("y", "仕様付き", "research", state="ready",
                            evidence_spec={
                                "input_version": "v1",
                                "required": [{"kind": "json",
                                              "path": "result.json"}]})
        self.db.transition("y", "running")
        body = json.dumps({"score": 0.5}).encode()
        ev = self.proof(name="result.json", body=body, kind="json")
        with self.assertRaises(EvidenceRequired):  # input_version 欠落
            self.db.transition("y", "done", evidence=ev)
        ev[0]["input_version"] = "v1"
        ev[0]["schema"] = {"score": {"type": "number", "min": 0, "max": 1}}
        self.assertEqual(
            self.db.transition("y", "done", evidence=ev)["state"], "done")
        self.assertEqual(self.db.list_evidence_records("y")[0]["input_version"],
                         "v1")

    def test_non_finite_json_rejected(self):
        for body in (b'{"score": NaN}', b'{"score": Infinity}',
                     b'{"score": 1e999}'):
            with self.subTest(body=body):
                path = self.root / "score.json"
                path.write_bytes(body)
                result = EvidenceVerifier().verify([EvidenceSpec(
                    str(path), kind="json",
                    schema={"score": {"type": "number", "min": 0, "max": 1}})])
                self.assertFalse(result.passed)
        violations = validate_schema(
            {"score": float("nan")},
            {"score": {"type": "number", "min": 0, "max": 1}})
        self.assertTrue(violations)
        with self.assertRaises(ValueError):
            canonical({"score": float("nan")})


if __name__ == "__main__":
    unittest.main()
