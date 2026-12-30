"""Astra 第6回判定の追随必須3件 (C-5 / C-4 / R10) の回帰テスト。

外部AIへの送信・課金・本番操作は一切行わない。一時ディレクトリと模擬だけ。

仕様変更の明記 (削除・skip化・緩和ではない):
- C-5: 公開版は復元照合による実行再開をコード上で保留する。保留の証明は試験専用
  の解除を戻した ``exthold.enforced_for_tests()`` の中、または試験パッケージを
  読み込まない別プロセスで行う。保留中の内部ロジックの検査 (固定簿・退役印など)
  は、従来どおり試験専用の解除状態の既存試験で行う。
- C-4: 完了済み・旧未検証のタスクへの pin 登録は Runner 経由でも拒否する。
  旧完了の再検証は pin・操作の確定が旧完了より前であることを要求する。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.kernel import ledger as ledger_mod
from agent_large.kernel.ledger import EvidenceRequired, InvalidTransition
from agent_large.migration import MigrationError, restore_to_separate_path
from agent_large.safety import exthold
from agent_large.ui import atomic
from agent_large.ui.atomic import PublishError, publish_set, read_published_set

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


def _run_py(code: str, *args) -> subprocess.CompletedProcess:
    """解除なし (試験パッケージを読み込まない) の別プロセスで実行する。"""
    prog = ("import sys; sys.path.insert(0, %r)\n" % str(ROOT)) + code
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", prog, *map(str, args)],
        capture_output=True, text=True, cwd=str(ROOT), timeout=120)


# ====================================================== C-5 復元照合の保留
class C5RestoreHoldTests(Tmp):
    def _origin(self, name="origin.db"):
        origin = self.root / name
        led = Ledger(str(origin), clock=lambda: NOW)
        led.create_task("t", "T", domain="dev", state="running")
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        runner.run("t", "v1", lambda: {"ok": 1}, stop_domain="dev")
        return origin, led, runner

    def _restore(self, origin, dest="C.db"):
        backup = self.root / "backup.db"
        if not backup.exists():
            a = sqlite3.connect(str(origin))
            b = sqlite3.connect(str(backup))
            try:
                a.backup(b)
            finally:
                b.close()
                a.close()
        restore_to_separate_path(backup, self.root / dest, current_db=origin)
        return self.root / dest

    @staticmethod
    def _can_run(path, version) -> bool:
        """台帳を開き直して新しい操作を実行できるか (二重実行可能の判定)。"""
        led = Ledger(str(path), clock=lambda: NOW)
        out = TwoPhaseRunner(led, clock=lambda: NOW).run(
            "t", version, lambda: {"ok": version}, stop_domain="dev")
        return out["status"] == "confirmed" and out.get("executed", True)

    def test_default_process_holds_reconcile_and_writes_nothing(self):
        origin, _led, _runner = self._origin()
        c = self._restore(origin)
        before = sqlite3.connect(str(c)).execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        out = _run_py(
            "import json, sys\n"
            "from agent_large.kernel import Ledger\n"
            "led = Ledger(sys.argv[1])\n"
            "print(json.dumps(led.reconcile_restore(sys.argv[2])))\n",
            c, origin)
        self.assertEqual(out.returncode, 0, out.stderr)
        res = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertFalse(res["reconciled"], res)
        self.assertIn("restore_reconcile_held", res["differences"])
        # 復元物は未照合・照会専用のまま、書込みも元台帳の退役もない
        after = sqlite3.connect(str(c)).execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        self.assertEqual(before, after)
        self.assertTrue(Ledger(str(c), clock=lambda: NOW).restore_unreconciled)
        self.assertFalse(Ledger(str(origin), clock=lambda: NOW)
                         .restore_unreconciled)
        self.assertTrue(self._can_run(origin, "v2"))
        self.assertFalse(self._can_run(c, "v3"))

    def test_hold_is_the_default_and_lift_is_test_only(self):
        self.assertTrue(exthold.RESTORE_RECONCILE_HELD)
        with exthold.enforced_for_tests():
            self.assertTrue(exthold.restore_reconcile_held())
        out = _run_py(
            "from agent_large.safety import exthold\n"
            "print(exthold.restore_reconcile_held())\n"
            "try:\n"
            "    exthold.lift_for_tests()\n"
            "except PermissionError:\n"
            "    print('denied')\n")
        self.assertEqual(out.stdout.split(), ["True", "denied"], out.stderr)

    def test_restored_copy_never_resumes_and_origin_stays_single(self):
        origin, _led, _runner = self._origin()
        c = self._restore(origin)
        with exthold.enforced_for_tests():
            restored = Ledger(str(c), clock=lambda: NOW)
            res = restored.reconcile_restore(str(origin))
        self.assertFalse(res["reconciled"], res)
        self.assertTrue(restored.restore_unreconciled)
        self.assertFalse(self._can_run(c, "v2"))
        self.assertTrue(self._can_run(origin, "v2"))

    def test_same_directory_copy_cannot_become_the_origin(self):
        origin, _led, _runner = self._origin()
        c = self._restore(origin)
        # 復元時点で元台帳と同内容の同一ディレクトリ内コピー
        shutil.copy(origin, self.root / "origin-backup.db")
        copy = Ledger(str(self.root / "origin-backup.db"), clock=lambda: NOW)
        self.assertTrue(copy.restore_unreconciled)
        # 復元後に本当の元台帳が進行する
        self.assertTrue(self._can_run(origin, "v2"))
        # コピーを照合元に指定しても、復元先は解除されず退役も起きない
        with exthold.enforced_for_tests():
            res = Ledger(str(c), clock=lambda: NOW).reconcile_restore(
                str(self.root / "origin-backup.db"))
        self.assertFalse(res["reconciled"], res)
        usable = [p for p in (origin, c, self.root / "origin-backup.db")
                  if not Ledger(str(p), clock=lambda: NOW).restore_unreconciled]
        self.assertEqual(usable, [origin])

    def test_origin_progress_after_restore_keeps_restore_unusable(self):
        origin, _led, _runner = self._origin()
        c = self._restore(origin)
        self.assertTrue(self._can_run(origin, "v2"))
        with exthold.enforced_for_tests():
            res = Ledger(str(c), clock=lambda: NOW).reconcile_restore(
                str(origin))
        self.assertFalse(res["reconciled"], res)
        self.assertFalse(self._can_run(c, "v3"))
        self.assertTrue(self._can_run(origin, "v4"))

    def test_two_restores_in_parallel_never_double_run(self):
        origin, _led, _runner = self._origin()
        c1 = self._restore(origin, "C1.db")
        c2 = self._restore(origin, "C2.db")
        results = {}

        def worker(name, path):
            results[name] = Ledger(str(path), clock=lambda: NOW) \
                .reconcile_restore(str(origin))
        with exthold.enforced_for_tests():
            threads = [threading.Thread(target=worker, args=(n, p))
                       for n, p in (("c1", c1), ("c2", c2))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertFalse(results["c1"]["reconciled"], results)
        self.assertFalse(results["c2"]["reconciled"], results)
        runnable = [p for p in (origin, c1, c2)
                    if not Ledger(str(p), clock=lambda: NOW)
                    .restore_unreconciled]
        self.assertEqual(runnable, [origin])

    def test_unreconciled_mark_is_committed_before_restored_name_appears(self):
        origin, _led, _runner = self._origin()
        backup = self.root / "backup.db"
        a = sqlite3.connect(str(origin))
        b = sqlite3.connect(str(backup))
        a.backup(b)
        b.close()
        a.close()
        dest = self.root / "C.db"
        seen = {}
        from agent_large import migration
        real = migration._publish_restored

        def spy(work, final):
            seen["dest_exists"] = os.path.lexists(final)
            con = sqlite3.connect(str(work))
            seen["flag"] = con.execute(
                "SELECT value FROM ledger_settings "
                "WHERE key='restore_unreconciled'").fetchone()
            con.close()
            return real(work, final)
        with mock.patch.object(migration, "_publish_restored", spy):
            restore_to_separate_path(backup, dest, current_db=origin)
        self.assertFalse(seen["dest_exists"])
        self.assertEqual(seen["flag"], ("1",))
        self.assertTrue(Ledger(str(dest), clock=lambda: NOW)
                        .restore_unreconciled)
        self.assertEqual(
            [p.name for p in self.root.iterdir() if "restoring" in p.name], [])

    def test_kill_at_publish_boundary_leaves_no_runnable_restore(self):
        origin, _led, _runner = self._origin()
        backup = self.root / "backup.db"
        a = sqlite3.connect(str(origin))
        b = sqlite3.connect(str(backup))
        a.backup(b)
        b.close()
        a.close()
        code = (
            "import os, signal, sys\n"
            "from agent_large import migration\n"
            "real = migration._publish_restored\n"
            "mode = sys.argv[4]\n"
            "def kill(work, final):\n"
            "    if mode == 'before':\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    real(work, final)\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "migration._publish_restored = kill\n"
            "migration.restore_to_separate_path(sys.argv[1], sys.argv[2],\n"
            "                                   current_db=sys.argv[3])\n")
        for mode in ("before", "after"):
            dest = self.root / f"K-{mode}.db"
            out = _run_py(code, backup, dest, origin, mode)
            self.assertEqual(out.returncode, -signal.SIGKILL, out.stderr)
            if mode == "before":
                self.assertFalse(os.path.lexists(dest))
            else:
                self.assertTrue(Ledger(str(dest), clock=lambda: NOW)
                                .restore_unreconciled)
            # 作業名の残りも、利用できない (未照合印が確定済み)
            for leftover in self.root.glob(f".K-{mode}.db.restoring-*"):
                if leftover.suffix in ("-wal", "-shm", "-journal"):
                    continue
                con = sqlite3.connect(str(leftover))
                flag = con.execute(
                    "SELECT value FROM ledger_settings "
                    "WHERE key='restore_unreconciled'").fetchone()
                con.close()
                self.assertEqual(flag, ("1",), leftover)
            self.assertFalse(Ledger(str(origin), clock=lambda: NOW)
                             .restore_unreconciled)
        self.assertTrue(self._can_run(origin, "v2"))

    def test_existing_destination_is_not_overwritten_and_work_is_removed(self):
        origin, _led, _runner = self._origin()
        c = self._restore(origin)
        marker = c.read_bytes()
        with self.assertRaises(MigrationError):
            restore_to_separate_path(self.root / "backup.db", c,
                                     current_db=origin)
        self.assertEqual(c.read_bytes(), marker)
        self.assertEqual(
            [p.name for p in self.root.iterdir() if "restoring" in p.name], [])

    def test_origin_uri_with_special_characters_is_readable(self):
        """OPUS6-C13: ``?``・``#``・``%`` を含むパスの照合元を読める。"""
        odd = self.root / "o#r?g%in"
        odd.mkdir()
        origin, _led, _runner = self._origin()
        target = odd / "origin.db"
        shutil.copy(origin, target)
        snap = Ledger._origin_snapshot(str(target))
        self.assertIsNotNone(snap)


# ====================================================== C-4 旧完了への後付け防止
class C4LegacyDoneTests(Tmp):
    PIN = {"run_id": "r1", "input_version": "v1", "spec_hash": "s1",
           "required": [{"path": "a.txt", "kind": "file"}]}

    def _ledger(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW,
                     evidence_root=str(self.root))
        led.create_task("t", "T", domain="dev", state="running")
        return led

    def _sql(self, *stmts):
        con = sqlite3.connect(str(self.root / "l.db"))
        for stmt in stmts:
            con.execute(*stmt) if isinstance(stmt, tuple) else con.execute(stmt)
        con.commit()
        con.close()

    def _flag_done(self):
        self._sql("UPDATE tasks SET state='done' WHERE task_id='t'",
                  "CREATE TABLE IF NOT EXISTS legacy_task_flags ("
                  "task_id TEXT PRIMARY KEY, flag TEXT NOT NULL, "
                  "reason TEXT NOT NULL DEFAULT '', "
                  "updated_at REAL NOT NULL DEFAULT 0)",
                  "INSERT OR REPLACE INTO legacy_task_flags "
                  "VALUES('t','legacy_unverified','',0)")

    @staticmethod
    def _done_event(led):
        with led._write_txn() as txn:
            led._append_event(txn, "KRN-01", "task_transition", "t",
                              payload={"from": "running", "to": "done"})

    def _evidence(self):
        (self.root / "a.txt").write_bytes(b"abc")
        return [{"path": str(self.root / "a.txt"), "kind": "file",
                 "verified": True, "size": 3,
                 "sha256": hashlib.sha256(b"abc").hexdigest(),
                 "task_id": "t", "run_id": "r1", "attempt_no": 1,
                 "input_version": "v1", "spec_hash": "s1"}]

    def _reverify(self, led):
        return led.reverify_legacy_done(
            "t", self._evidence(), run_id="r1", attempt_no=1,
            input_version="v1", spec_hash="s1")

    def _count(self, table):
        con = sqlite3.connect(str(self.root / "l.db"))
        n = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        con.close()
        return n

    def test_runner_cannot_pin_after_legacy_done(self):
        led = self._ledger()
        self._flag_done()
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        pins, effects = self._count("run_pins"), self._count("effects")
        with self.assertRaises(InvalidTransition):
            runner.run("t", "v1", lambda: {"ok": 1},
                       spec_hash="s1", pin=dict(self.PIN))
        # 後付けの pin も操作も残らない (同じトランザクションで巻き戻る)
        self.assertEqual(self._count("run_pins"), pins)
        self.assertEqual(self._count("effects"), effects)
        with self.assertRaises(EvidenceRequired):
            self._reverify(led)
        self.assertTrue(led.get_task("t")["legacy_unverified"])

    def test_runner_cannot_pin_after_plain_done_task(self):
        led = self._ledger()
        self._sql("UPDATE tasks SET state='done' WHERE task_id='t'")
        with self.assertRaises(InvalidTransition):
            TwoPhaseRunner(led, clock=lambda: NOW).run(
                "t", "v1", lambda: {"ok": 1},
                spec_hash="s1", pin=dict(self.PIN))
        self.assertEqual(self._count("run_pins"), 0)

    def test_pin_in_txn_rejects_binding_existing_pin_after_done(self):
        led = self._ledger()
        led.pin_run("t", run_id="r1", attempt_no=1, input_version="v1",
                    spec_hash="s1", required=self.PIN["required"])
        self._flag_done()
        norm, body = led._normalize_pin("r1", 1, "v1", "s1",
                                        self.PIN["required"])
        with self.assertRaises(InvalidTransition):
            with led._write_txn() as conn:
                led._pin_in_txn(conn, "t", "r1", 1, "v1", "s1", norm, body,
                                effect_key="k-late")
        self.assertEqual(led.get_run_pin("t", "r1", 1)["effect_key"], "")
        # 新規の試行番号の固定も拒否
        norm2, body2 = led._normalize_pin("r1", 2, "v1", "s1",
                                          self.PIN["required"])
        with self.assertRaises(InvalidTransition):
            with led._write_txn() as conn:
                led._pin_in_txn(conn, "t", "r1", 2, "v1", "s1", norm2, body2,
                                effect_key="k2")
        self.assertIsNone(led.get_run_pin("t", "r1", 2))

    def test_repeat_of_bound_operation_after_done_changes_nothing(self):
        led = self._ledger()
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        runner.run("t", "v1", lambda: {"ok": 1},
                   spec_hash="s1", pin=dict(self.PIN))
        self._flag_done()
        before = (self._count("run_pins"), self._count("effects"))
        again = runner.run("t", "v1", lambda: {"ok": 1},
                           spec_hash="s1", pin=dict(self.PIN))
        self.assertEqual(again["status"], "duplicate_confirmed")
        self.assertEqual(before, (self._count("run_pins"),
                                  self._count("effects")))

    def _run_then_done(self, led, *, event_before_run=False):
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        if event_before_run:
            self._done_event(led)
        runner.run("t", "v1", lambda: {"ok": 1},
                   spec_hash="s1", pin=dict(self.PIN))
        if not event_before_run:
            self._done_event(led)
        self._flag_done()

    def test_matching_pre_done_operation_still_reverifies(self):
        led = self._ledger()
        self._run_then_done(led)
        self._reverify(led)
        self.assertFalse(led.get_task("t")["legacy_unverified"])

    def test_effect_attempt_input_or_spec_mismatch_keeps_flag(self):
        for column, value in (("attempts", 2), ("input_version", "other"),
                              ("spec_hash", "other")):
            with self.subTest(column=column):
                self._tmp.cleanup()
                self._tmp = tempfile.TemporaryDirectory()
                self.root = Path(self._tmp.name)
                led = self._ledger()
                self._run_then_done(led)
                self._sql((f"UPDATE effects SET {column}=? WHERE task_id='t'",
                           (value,)))
                with self.assertRaises(EvidenceRequired):
                    self._reverify(led)
                self.assertTrue(led.get_task("t")["legacy_unverified"])

    def test_operation_not_provably_before_done_keeps_flag(self):
        # 完了の記録が操作・pin より前 (= 完了後の操作) なら解除しない
        led = self._ledger()
        self._run_then_done(led, event_before_run=True)
        with self.assertRaises(EvidenceRequired):
            self._reverify(led)
        self.assertTrue(led.get_task("t")["legacy_unverified"])

    def test_no_done_record_keeps_flag(self):
        led = self._ledger()
        TwoPhaseRunner(led, clock=lambda: NOW).run(
            "t", "v1", lambda: {"ok": 1}, spec_hash="s1",
            pin=dict(self.PIN))
        self._flag_done()  # 完了の記録 (イベント) なし
        with self.assertRaises(EvidenceRequired):
            self._reverify(led)
        self.assertTrue(led.get_task("t")["legacy_unverified"])

    def test_operation_changed_during_verification_keeps_flag(self):
        """旗を外す書込みの中でも、操作と pin の対応を再確認する。"""
        led = self._ledger()
        self._run_then_done(led)
        real = ledger_mod._verify_evidence
        sql = self._sql

        def tamper(*args, **kwargs):
            sql(("UPDATE effects SET input_version='zz' WHERE task_id='t'",))
            return real(*args, **kwargs)
        with mock.patch.object(ledger_mod, "_verify_evidence", tamper):
            with self.assertRaises(EvidenceRequired):
                self._reverify(led)
        self.assertTrue(led.get_task("t")["legacy_unverified"])


# ====================================================== R10 移行時の参照先消失
def _legacy_files(out: Path, **files):
    out.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (out / name).write_bytes(text.encode())


def _release_ok(test: unittest.TestCase, out: Path, expect: dict):
    """current の参照先が実在し、公開パスから一式を読める (参照先消失0件)。"""
    current = out / "current"
    test.assertTrue(current.is_symlink())
    test.assertTrue(Path(os.path.realpath(current)).is_dir(), "current 参照先消失")
    version, data = read_published_set(out)
    test.assertTrue(version)
    for name, text in expect.items():
        test.assertEqual((out / name).read_bytes(), text.encode(), name)
        test.assertEqual(data.get(name), text.encode(), name)
    for link in out.iterdir():
        if link.is_symlink():
            test.assertTrue(link.exists() or link.name.startswith(".")
                            or link.name == "current", f"参照先なし: {link}")


class R10MigrationFailureTests(Tmp):
    def _fail_after_switch(self, out: Path, *, prefix="v-legacy"):
        """current が移行版へ切り替わった直後の out 同期だけ失敗させる。"""
        real = atomic._fsync_dir
        state = {"done": False}

        def flaky(path):
            if not state["done"] and Path(path) == out \
                    and (out / "current").is_symlink() \
                    and os.path.realpath(out / "current").split(os.sep)[-1] \
                    .startswith(prefix):
                state["done"] = True
                raise OSError("injected fsync failure")
            return real(path)
        return mock.patch.object(atomic, "_fsync_dir", flaky)

    def test_first_migration_sync_failure_after_switch_keeps_current_valid(self):
        out = self.root / "ui"
        _legacy_files(out, **{"a.html": "<p>old-a</p>", "b.json": "{\"v\": 1}"})
        with self._fail_after_switch(out):
            with self.assertRaises(OSError):
                publish_set(out, {"a.html": b"<p>new-a</p>",
                                  "b.json": b"{\"v\": 2}"})
        # 旧ファイルは読め、current の参照先 (旧版の写し) も残っている
        _release_ok(self, out, {"a.html": "<p>old-a</p>", "b.json": "{\"v\": 1}"})
        # 再実行で新版へ進める
        publish_set(out, {"a.html": b"<p>new-a</p>", "b.json": b"{\"v\": 2}"})
        _release_ok(self, out, {"a.html": "<p>new-a</p>", "b.json": "{\"v\": 2}"})

    def test_partial_migration_sync_failure_after_switch_keeps_current_valid(self):
        out = self.root / "ui"
        publish_set(out, {"a.html": b"<p>a1</p>"})
        # 一部だけ移行済み: 公開済みの一式に無い旧形式ファイルが残っている
        (out / "b.json").write_bytes(b"{\"v\": 1}")
        with self._fail_after_switch(out):
            with self.assertRaises(OSError):
                publish_set(out, {"a.html": b"<p>a2</p>",
                                  "b.json": b"{\"v\": 2}"})
        _release_ok(self, out, {"a.html": "<p>a1</p>", "b.json": "{\"v\": 1}"})
        publish_set(out, {"a.html": b"<p>a2</p>", "b.json": b"{\"v\": 2}"})
        _release_ok(self, out, {"a.html": "<p>a2</p>", "b.json": "{\"v\": 2}"})

    def test_failure_before_switch_removes_only_unreferenced_version(self):
        out = self.root / "ui"
        _legacy_files(out, **{"a.html": "<p>old</p>"})
        real = atomic.os.symlink

        def boom(src, dst, *a, **k):
            if str(src).startswith("releases"):
                raise OSError("injected symlink failure")
            return real(src, dst, *a, **k)
        with mock.patch.object(atomic.os, "symlink", boom):
            with self.assertRaises(OSError):
                publish_set(out, {"a.html": b"<p>new</p>"})
        self.assertEqual((out / "a.html").read_bytes(), b"<p>old</p>")
        self.assertFalse((out / "current").is_symlink())
        self.assertEqual(list((out / "releases").iterdir()), [])

    def test_discard_never_removes_the_release_current_points_to(self):
        out = self.root / "ui"
        publish_set(out, {"a.html": b"<p>a</p>"})
        release = Path(os.path.realpath(out / "current"))
        atomic._discard_release(out / "current", release)
        self.assertTrue(release.is_dir())
        other = out / "releases" / "v-unreferenced"
        other.mkdir()
        atomic._discard_release(out / "current", other)
        self.assertFalse(other.exists())


class R10KillTests(Tmp):
    """子プロセスを指定地点で SIGKILL し、強制終了を実際に確認する。"""

    CODE = (
        "import os, signal, sys\n"
        "from pathlib import Path\n"
        "from agent_large.ui import atomic\n"
        "out = Path(sys.argv[1]); mode = sys.argv[2]\n"
        "real = atomic._fsync_dir\n"
        "state = {'n': 0}\n"
        "def kill(path):\n"
        "    cur = out / 'current'\n"
        "    if mode in ('first', 'partial') and Path(path) == out \\\n"
        "            and cur.is_symlink() and os.path.realpath(cur) \\\n"
        "            .split(os.sep)[-1].startswith('v-legacy'):\n"
        "        os.kill(os.getpid(), signal.SIGKILL)\n"
        "    return real(path)\n"
        "atomic._fsync_dir = kill\n"
        "if mode == 'remove':\n"
        "    real_link = atomic._ensure_link\n"
        "    def link(o, name):\n"
        "        real_link(o, name)\n"
        "        state['n'] += 1\n"
        "        if state['n'] == 2:\n"
        "            os.kill(os.getpid(), signal.SIGKILL)\n"
        "    atomic._ensure_link = link\n"
        "    atomic.publish_set(out, {'a.html': b'<p>a2</p>'},\n"
        "                       remove=['gone.json'])\n"
        "else:\n"
        "    atomic.publish_set(out, {'a.html': b'<p>new</p>',\n"
        "                             'b.json': b'{\"v\": 2}'})\n")

    def _kill(self, out, mode):
        proc = _run_py(self.CODE, out, mode)
        self.assertEqual(proc.returncode, -signal.SIGKILL,
                         (proc.returncode, proc.stderr))

    def test_kill_right_after_first_migration_switch(self):
        out = self.root / "ui"
        _legacy_files(out, **{"a.html": "<p>old</p>", "b.json": "{\"v\": 1}"})
        self._kill(out, "first")
        _release_ok(self, out, {"a.html": "<p>old</p>", "b.json": "{\"v\": 1}"})
        publish_set(out, {"a.html": b"<p>new</p>", "b.json": b"{\"v\": 2}"})
        _release_ok(self, out, {"a.html": "<p>new</p>", "b.json": "{\"v\": 2}"})

    def test_kill_right_after_partial_migration_switch(self):
        out = self.root / "ui"
        publish_set(out, {"a.html": b"<p>old</p>"})
        (out / "b.json").write_bytes(b"{\"v\": 1}")
        self._kill(out, "partial")
        _release_ok(self, out, {"a.html": "<p>old</p>", "b.json": "{\"v\": 1}"})

    def test_kill_between_switch_and_remove_leaves_no_permanent_dangling(self):
        out = self.root / "ui"
        publish_set(out, {"a.html": b"<p>a1</p>", "gone.json": b"{}"})
        self._kill(out, "remove")
        # 切替後・リンク削除前: 一式は新版で、削除対象のリンクだけ残っている
        version, data = read_published_set(out)
        self.assertEqual(data["a.html"], b"<p>a2</p>")
        self.assertNotIn("gone.json", data)
        self.assertTrue((out / "gone.json").is_symlink())
        # 次の公開で、参照先のないリンクを回収する (OPUS6-C12)
        publish_set(out, {"a.html": b"<p>a3</p>"})
        self.assertFalse(os.path.lexists(out / "gone.json"))
        _release_ok(self, out, {"a.html": "<p>a3</p>"})


if __name__ == "__main__":
    unittest.main()
