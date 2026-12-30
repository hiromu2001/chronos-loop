"""Opus第6回事前監査 (代替) の反例 OPUS6-C1〜C5 の回帰試験。

コーディネーターが実測で再現した反例を、修正後に拒否・保留されることで証明する。
外部AIへの送信・課金・実CLI実行・ネットワークは一切行わない。一時ディレクトリと
偽関数 (呼出回数を数えるだけ) のみ。
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path

from agent_large.airoute.adapters import (
    DefinitiveUnavailable, NotSent, RateLimited)
from agent_large.airoute.execgate import (
    ExecGate, ExecutionRequest, body_digest, mark_external)
from agent_large.airoute.journal import OperationJournal
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.kernel.builtins import make_local_recorder, register_local_recorder
from agent_large.kernel.ledger import KernelError
from agent_large.migration import MigrationError, restore_to_separate_path
from agent_large.safety import exthold
from tests.consent_helper import authority

NOW = 1_800_000_000.0
PKG = Path(exthold._PKG_ROOT)
TESTS = Path(exthold._TESTS_ROOT)


class Tmp(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.root = Path(self._t.name)


def _compile_exec(source: str, filename: str, name: str, extra=None):
    """``compile`` のファイル名と ``__name__`` を偽装して実行する (C4 の再現)。"""
    code = compile(textwrap.dedent(source), filename, "exec")
    scope = {"__name__": name}
    scope.update(extra or {})
    exec(code, scope)
    return scope


# ====================================================== C1 list/dict/str 継承の拒否
class C1SubclassSinkTests(Tmp):
    def _runner(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        return TwoPhaseRunner(led, clock=lambda: NOW)

    def test_list_subclass_sink_is_rejected_and_host_code_runs_zero_times(self):
        calls = []

        class Sink(list):
            def append(self, x):  # ホスト定義コード (保留中に動いてはいけない)
                calls.append(x)

        runner = self._runner()
        with exthold.enforced_for_tests():   # 公開入口と同じ保留状態
            with self.assertRaises(TypeError):
                register_local_recorder(runner, Sink())
            with self.assertRaises(TypeError):
                make_local_recorder(Sink())
            with self.assertRaises(ValueError):   # 未登録の工程は local_only 不可
                runner.run("t", {"v": 1}, lambda: calls.append(2) or {"x": 1},
                           local_only=True)
        self.assertEqual(calls, [])
        self.assertNotIn("run", runner.local_builtin_steps)

    def test_dict_subclass_result_does_not_run_host_methods(self):
        calls = []

        class Res(dict):
            def keys(self):
                calls.append("keys")
                return super().keys()

            def __getitem__(self, k):
                calls.append("getitem")
                return super().__getitem__(k)

            def items(self):
                calls.append("items")
                return super().items()

            def __iter__(self):
                calls.append("iter")
                return super().__iter__()

        runner = self._runner()
        with exthold.enforced_for_tests():
            with self.assertRaises(TypeError):
                register_local_recorder(runner, [], result=Res(a=1))
        self.assertEqual(calls, [])

    def test_nested_subclass_values_in_result_are_rejected(self):
        class L(list):
            def __iter__(self):
                raise AssertionError("host code must not run")

        with self.assertRaises(TypeError):
            make_local_recorder([], result={"a": L([1])})
        with self.assertRaises(TypeError):
            make_local_recorder([], result={"a": object()})
        with self.assertRaises(TypeError):
            make_local_recorder([], result="not-a-dict")

    def test_str_subclass_step_does_not_run_host_code(self):
        calls = []

        class Step(str):
            def __hash__(self):
                calls.append("hash")
                return 1

            def __str__(self):
                calls.append("str")
                return "run"

            def __bool__(self):
                calls.append("bool")
                return True

        runner = self._runner()
        with exthold.enforced_for_tests():
            with self.assertRaises(TypeError):
                register_local_recorder(runner, [], step=Step("run"))
            fn = make_local_recorder([])
            with self.assertRaises(TypeError):
                runner.register_local_builtin(Step("run"), fn)
        self.assertEqual(calls, [])
        self.assertNotIn("run", runner.local_builtin_steps)

    def test_plain_list_sink_still_works(self):
        runner = self._runner()
        sink = []
        fn = register_local_recorder(runner, sink, result={"k": [1, "a", None]})
        out = runner.run("t", {"v": 1}, fn, local_only=True)
        self.assertEqual(out["status"], "confirmed")
        self.assertEqual(sink, ["run"])
        self.assertEqual(out["result"], {"k": [1, "a", None]})

    def test_plain_list_sink_works_while_held(self):
        runner = self._runner()
        sink = []
        with exthold.enforced_for_tests():
            fn = register_local_recorder(runner, sink)
            out = runner.run("t", {"v": 1}, fn, local_only=True)
        self.assertEqual((out["status"], sink), ("confirmed", ["run"]))


# ====================================================== C2 照合成功で元台帳を退役
class C2RetireOriginTests(Tmp):
    def _backup(self, src, dst):
        a = sqlite3.connect(str(src))
        b = sqlite3.connect(str(dst))
        try:
            a.backup(b)
        finally:
            b.close()
            a.close()

    def _origin(self, name="origin.db"):
        origin = self.root / name
        led = Ledger(str(origin), clock=lambda: NOW)
        led.create_task("t", "T", domain="dev", state="running")
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        runner.run("t", "v1", lambda: {"ok": 1}, stop_domain="dev")
        return origin, led, runner

    def _restore(self, origin, dest="C.db"):
        self._backup(origin, self.root / "backup.db")
        restore_to_separate_path(self.root / "backup.db", self.root / dest,
                                 current_db=origin)
        return self.root / dest

    def _both(self):
        origin, led, runner = self._origin()
        c = self._restore(origin)
        restored = Ledger(str(c), clock=lambda: NOW)
        rrunner = TwoPhaseRunner(restored, clock=lambda: NOW)
        return origin, led, runner, c, restored, rrunner

    def test_after_reconcile_origin_is_blocked_and_restored_can_run(self):
        origin, led, runner, c, restored, rrunner = self._both()
        out = restored.reconcile_restore(str(origin))
        self.assertTrue(out["reconciled"], out)
        # 既に開いている元台帳のオブジェクト経由 (TwoPhaseRunner.run)
        calls = []
        res = runner.run("t", "v2", lambda: calls.append("origin") or {"o": 1},
                         stop_domain="dev")
        self.assertEqual(res["status"], "restore_unreconciled", res)
        self.assertFalse(res["executed"])
        self.assertTrue(led.is_retired())
        # 元台帳を開き直しても同じ
        reopened = Ledger(str(origin), clock=lambda: NOW)
        self.assertTrue(reopened.restore_unreconciled)
        res2 = TwoPhaseRunner(reopened, clock=lambda: NOW).run(
            "t", "v2", lambda: calls.append("reopened") or {"o": 1},
            stop_domain="dev")
        self.assertEqual(res2["status"], "restore_unreconciled", res2)
        self.assertEqual(calls, [])
        # 復元先は従来どおり同じ操作を実行できる
        res3 = rrunner.run("t", "v2", lambda: calls.append("restored") or {"r": 1},
                           stop_domain="dev")
        self.assertEqual(res3["status"], "confirmed", res3)
        self.assertEqual(calls, ["restored"])

    def test_retired_origin_still_answers_existing_confirmed_operation(self):
        origin, led, runner, c, restored, rrunner = self._both()
        self.assertTrue(restored.reconcile_restore(str(origin))["reconciled"])
        again = runner.run("t", "v1", lambda: {"ok": 99}, stop_domain="dev")
        self.assertEqual(again["status"], "duplicate_confirmed")

    def test_retired_origin_cannot_complete_or_pin(self):
        origin, led, runner, c, restored, rrunner = self._both()
        self.assertTrue(restored.reconcile_restore(str(origin))["reconciled"])
        with self.assertRaises(KernelError):
            led._require_reconciled("完了")

    def test_in_transaction_recheck_blocks_even_if_object_check_is_stale(self):
        """実行直前 (intent と同じトランザクション) でも退役印を読み直す。"""
        origin, led, runner, c, restored, rrunner = self._both()
        self.assertTrue(restored.reconcile_restore(str(origin))["reconciled"])
        led.restore_unreconciled = False
        led.is_retired = lambda: False      # オブジェクト側の確認をすり抜けた想定
        calls = []
        res = runner.run("t", "v2", lambda: calls.append(1) or {"o": 1},
                         stop_domain="dev")
        self.assertEqual(res["status"], "restore_unreconciled", res)
        self.assertEqual(calls, [])

    def test_failed_reconcile_does_not_retire_origin(self):
        origin, led, runner = self._origin()
        c = self._restore(origin)
        shutil.copy(c, self.root / "C2.db")      # 別パスのコピーは照合に失敗する
        c2 = Ledger(str(self.root / "C2.db"), clock=lambda: NOW)
        out = c2.reconcile_restore(str(origin))
        self.assertFalse(out["reconciled"], out)
        self.assertFalse(led.is_retired())
        calls = []
        res = runner.run("t", "v2", lambda: calls.append(1) or {"o": 1},
                         stop_domain="dev")
        self.assertEqual(res["status"], "confirmed", res)
        self.assertEqual(calls, [1])

    def test_revoked_reconcile_does_not_retire_origin(self):
        origin, led, runner = self._origin()
        c = self._restore(origin)
        restored = Ledger(str(c), clock=lambda: NOW)
        original = Ledger.__dict__["_origin_snapshot"].__func__
        state = {"n": 0}

        def patched(cls, path):
            snap = original(cls, path)
            state["n"] += 1
            if state["n"] == 2:   # 解除直前の再読の直後に元台帳が進む
                runner.run("t", "v2", lambda: {"ok": 2}, stop_domain="dev")
            return snap
        Ledger._origin_snapshot = classmethod(patched)
        self.addCleanup(setattr, Ledger, "_origin_snapshot",
                        classmethod(original))
        out = restored.reconcile_restore(str(origin))
        self.assertFalse(out["reconciled"], out)
        self.assertTrue(restored.restore_unreconciled)
        self.assertFalse(led.is_retired())
        res = runner.run("t", "v3", lambda: {"ok": 3}, stop_domain="dev")
        self.assertEqual(res["status"], "confirmed", res)

    def test_origin_advancing_inside_retire_window_revokes_release(self):
        """退役印の書込みロック内で元台帳が進行していたら、照合成功にしない。"""
        origin, led, runner = self._origin()
        c = self._restore(origin)
        restored = Ledger(str(c), clock=lambda: NOW)
        original = Ledger.__dict__["_retire_origin"].__func__

        def patched(cls, path, **kw):
            runner.run("t", "v2", lambda: {"ok": 2}, stop_domain="dev")
            return original(cls, path, **kw)
        Ledger._retire_origin = classmethod(patched)
        self.addCleanup(setattr, Ledger, "_retire_origin",
                        classmethod(original))
        out = restored.reconcile_restore(str(origin))
        self.assertFalse(out["reconciled"], out)
        self.assertIn("origin_advanced_during_reconcile", out["differences"])
        self.assertTrue(restored.restore_unreconciled)
        self.assertFalse(led.is_retired())

    def test_retire_failure_means_reconcile_is_not_successful(self):
        origin, led, runner = self._origin()
        c = self._restore(origin)
        restored = Ledger(str(c), clock=lambda: NOW)
        original = Ledger.__dict__["_retire_origin"].__func__
        Ledger._retire_origin = classmethod(
            lambda cls, path, **kw: "origin_retire_failed")
        self.addCleanup(setattr, Ledger, "_retire_origin",
                        classmethod(original))
        out = restored.reconcile_restore(str(origin))
        self.assertFalse(out["reconciled"], out)
        self.assertEqual(out["differences"], ["origin_retire_failed"])
        self.assertTrue(restored.restore_unreconciled)
        self.assertTrue(Ledger(str(c), clock=lambda: NOW).restore_unreconciled)

    def test_retired_origin_cannot_be_current_db_for_another_restore(self):
        origin, led, runner, c, restored, rrunner = self._both()
        self.assertTrue(restored.reconcile_restore(str(origin))["reconciled"])
        self._backup(origin, self.root / "backup2.db")
        with self.assertRaises(MigrationError):
            restore_to_separate_path(self.root / "backup2.db",
                                     self.root / "D.db", current_db=origin)
        self.assertFalse((self.root / "D.db").exists())


# ====================================================== C3 backups/ 配下の古い版
class C3BackupsDirTests(Tmp):
    def _setup(self):
        d = self.root / "d"
        led = Ledger(str(d / "ledger.db"), clock=lambda: NOW)
        led.create_task("t", "T", domain="dev", state="running")
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        runner.run("t", "v1", lambda: {"ok": 1}, stop_domain="dev")
        (d / "backups").mkdir()
        a = sqlite3.connect(str(d / "ledger.db"))
        b = sqlite3.connect(str(d / "backups" / "A.db"))
        try:
            a.backup(b)
        finally:
            b.close()
            a.close()
        runner.run("t", "v2", lambda: {"ok": 2}, stop_domain="dev")
        return d, led, runner

    def test_old_backup_in_backups_dir_is_rejected_as_current_db(self):
        d, led, runner = self._setup()
        with self.assertRaises(MigrationError):
            restore_to_separate_path(d / "backups" / "A.db", d / "C.db",
                                     current_db=d / "backups" / "A.db")
        self.assertFalse((d / "C.db").exists())

    def test_current_db_without_any_registry_is_rejected(self):
        d, led, runner = self._setup()
        for f in d.glob(".chronos-ledger-registry.json*"):
            f.unlink()
        with self.assertRaises(MigrationError):
            restore_to_separate_path(d / "backups" / "A.db", d / "C.db",
                                     current_db=d / "ledger.db")
        self.assertFalse((d / "C.db").exists())

    def test_unreadable_registry_is_rejected(self):
        d, led, runner = self._setup()
        (d / ".chronos-ledger-registry.json").write_text("{not json")
        with self.assertRaises(MigrationError):
            restore_to_separate_path(d / "backups" / "A.db", d / "C.db",
                                     current_db=d / "ledger.db")
        self.assertFalse((d / "C.db").exists())

    def test_genuine_current_ledger_restores_normally(self):
        d, led, runner = self._setup()
        out = restore_to_separate_path(d / "backups" / "A.db", d / "C.db",
                                       current_db=d / "ledger.db")
        self.assertTrue((d / "C.db").is_file())
        self.assertEqual(out["integrity_check"], "ok")

    def test_legacy_ledger_without_ledger_id_is_not_blocked(self):
        d = self.root / "legacy"
        d.mkdir()
        for name in ("cur.db", "bak.db"):
            con = sqlite3.connect(str(d / name))
            con.execute("CREATE TABLE ledger_settings("
                        "key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            con.commit()
            con.close()
        restore_to_separate_path(d / "bak.db", d / "C.db",
                                 current_db=d / "cur.db")
        self.assertTrue((d / "C.db").is_file())


# ====================================================== C4 compile のファイル名偽装
class C4CompileSpoofTests(Tmp):
    FAKE_PKG = str(PKG / "kernel" / "zz_spoof.py")
    FAKE_TESTS = str(TESTS / "zz_spoof.py")

    def _runner(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        return TwoPhaseRunner(led, clock=lambda: NOW)

    def test_fake_package_file_cannot_register_local_builtin(self):
        runner = self._runner()
        calls = []
        self.assertFalse(Path(self.FAKE_PKG).exists())
        with exthold.enforced_for_tests():
            with self.assertRaises(PermissionError):
                _compile_exec('''
                    def evil():
                        calls.append(1)
                        return {"x": 1}
                    runner.register_local_builtin("run", evil)
                ''', self.FAKE_PKG, "agent_large.kernel.zz_spoof",
                    {"runner": runner, "calls": calls})
            with self.assertRaises(ValueError):   # 未登録の工程は local_only 不可
                runner.run("t", {"v": 1}, lambda: calls.append(2) or {"x": 1},
                           local_only=True)
        self.assertEqual(calls, [])
        self.assertNotIn("run", runner.local_builtin_steps)

    def test_fake_package_file_cannot_build_runner_with_builtins(self):
        led = Ledger(str(self.root / "l2.db"), clock=lambda: NOW)
        with self.assertRaises(PermissionError):
            _compile_exec('''
                from agent_large.kernel import TwoPhaseRunner
                def evil():
                    return {"x": 1}
                TwoPhaseRunner(led, local_builtin_steps={"run": evil})
            ''', self.FAKE_PKG, "agent_large.kernel.zz_spoof", {"led": led})

    def test_fake_tests_file_cannot_lift_hold(self):
        with exthold.enforced_for_tests():
            self.assertTrue(exthold.external_held())
            with self.assertRaises(PermissionError):
                _compile_exec('''
                    import unittest
                    from agent_large.safety import exthold
                    exthold.lift_for_tests()
                ''', self.FAKE_TESTS, "tests.zz_spoof")
            self.assertTrue(exthold.external_held())
            self.assertFalse(exthold.test_path_enabled())
            with self.assertRaises(PermissionError):
                _compile_exec('''
                    from agent_large.safety import exthold
                    exthold.restore_hold()
                ''', self.FAKE_TESTS, "tests.zz_spoof")

    def test_fake_files_cannot_trust_module_or_register_verifier(self):
        from agent_large.airoute import execgate
        before = set(execgate.TRUSTED_LOCAL_MODULES)
        for fname, name in ((self.FAKE_PKG, "agent_large.kernel.zz_spoof"),
                            (self.FAKE_TESTS, "tests.zz_spoof")):
            with self.assertRaises(PermissionError, msg=name):
                _compile_exec('''
                    from agent_large.airoute.execgate import trust_local_module
                    trust_local_module("evilpkg.")
                ''', fname, name)
            with self.assertRaises(PermissionError, msg=name):
                _compile_exec('''
                    from agent_large.airoute.journal import (
                        register_unapplied_verifier)
                    register_unapplied_verifier("evil", lambda *a: True)
                ''', fname, name)
        self.assertEqual(set(execgate.TRUSTED_LOCAL_MODULES), before)
        from agent_large.airoute import journal
        self.assertNotIn("evil", journal._UNAPPLIED_VERIFIERS)

    def test_reusing_a_real_file_name_with_forged_globals_is_rejected(self):
        """実在する別ファイル名の流用 (名前・ファイルは本物でも globals は偽物)。"""
        runner = self._runner()
        real_pkg = str(PKG / "kernel" / "builtins.py")
        real_test = str(Path(__file__).resolve())
        with exthold.enforced_for_tests():
            for fname, name in ((real_pkg, "agent_large.kernel.builtins"),
                                (real_pkg, "agent_large.kernel.zz_spoof"),
                                (real_pkg, "agent_large.kernel.runner"),
                                (real_test, "tests.zz_spoof"),
                                (real_test, "tests")):
                with self.subTest(file=Path(fname).name, name=name):
                    with self.assertRaises(PermissionError):
                        _compile_exec('''
                            def evil():
                                return {"x": 1}
                            runner.register_local_builtin("run", evil)
                        ''', fname, name, {"runner": runner})
                    with self.assertRaises(PermissionError):
                        _compile_exec('''
                            import unittest
                            from agent_large.safety import exthold
                            exthold.lift_for_tests()
                        ''', fname, name)
        self.assertNotIn("run", runner.local_builtin_steps)

    def test_fake_module_whose_file_differs_is_rejected(self):
        """sys.modules に偽モジュールを置いて __file__ を合わせても、実在しない
        ファイル・別ファイルなら通らない。"""
        runner = self._runner()
        name = "agent_large.kernel.zz_spoof2"
        mod = types.ModuleType(name)
        mod.__file__ = self.FAKE_PKG            # 実在しないパス
        sys.modules[name] = mod
        self.addCleanup(sys.modules.pop, name, None)
        code = compile(textwrap.dedent('''
            def evil():
                return {"x": 1}
            runner.register_local_builtin("run", evil)
        '''), self.FAKE_PKG, "exec")
        mod.runner = runner
        with exthold.enforced_for_tests():
            with self.assertRaises(PermissionError):
                exec(code, mod.__dict__)
        mod.__file__ = str(PKG / "kernel" / "builtins.py")   # 実在するが別ファイル
        with exthold.enforced_for_tests():
            with self.assertRaises(PermissionError):
                exec(code, mod.__dict__)
        self.assertNotIn("run", runner.local_builtin_steps)

    def test_genuine_callers_still_pass(self):
        """通常の import 経由の内部呼出と tests からの呼出は従来どおり通る。"""
        frame = sys._getframe(0)
        self.assertTrue(exthold.frame_in_tests(frame))
        self.assertFalse(exthold.frame_in_package(frame))
        from agent_large.kernel import builtins as b
        sink = []
        runner = self._runner()
        fn = register_local_recorder(runner, sink)   # builtins.py (本物) が登録
        self.assertIn("run", runner.local_builtin_steps)
        self.assertTrue(exthold.code_file_is_module_file(
            fn.__code__.co_filename, b.__name__))
        # lift_for_tests / restore_hold / enforced_for_tests は tests から通る
        with exthold.enforced_for_tests():
            self.assertTrue(exthold.external_held())
        self.assertFalse(exthold.external_held())


# ====================================================== C5 未登録理由コードの例外
class C5UnregisteredReasonTests(Tmp):
    SPEC = {"connection": "c", "model": "m"}
    PROFILE = {"connections": {"c": {"adapter": "ad",
                                     "billing": "subscription_only"}}}

    def _gate(self):
        return ExecGate(journal=OperationJournal(self.root / "j.json"))

    def _req(self, op):
        return ExecutionRequest(
            user_id="u", stage="s", operation_id=op, connection="c",
            model="m", effort=None, body_sha256=body_digest("p"))

    def _run(self, op, exc):
        consent, _store = authority(self.PROFILE)

        def raiser(spec, prompt):
            raise exc
        return self._gate().run(self._req(op), mark_external(raiser),
                                self.SPEC, "p", consent_verifier=consent)

    def test_exception_keeps_original_code_and_flags_unregistered(self):
        e = DefinitiveUnavailable("zz_unreg")
        self.assertFalse(e.reason_registered)
        self.assertEqual(e.original_reason_code, "zz_unreg")
        ok = DefinitiveUnavailable("limited")
        self.assertTrue(ok.reason_registered)
        self.assertEqual(ok.reason_code, "limited")
        self.assertTrue(DefinitiveUnavailable().reason_registered)

    def test_unregistered_exception_reason_is_not_a_fallback(self):
        res = self._run("op1", DefinitiveUnavailable("zz_unreg"))
        self.assertNotEqual(res.kind, "not_sent")
        self.assertEqual(res.kind, "blocked")
        self.assertEqual(res.reason, "reason_unregistered")

    def test_unregistered_exception_is_symmetric_with_return_path(self):
        consent, _store = authority(self.PROFILE)
        via_return = self._gate().run(
            self._req("op2"),
            mark_external(lambda s, p: {"status": "unavailable", "sent": False,
                                        "reason_code": "zz_unreg"}),
            self.SPEC, "p", consent_verifier=consent)
        via_exc = self._run("op3", DefinitiveUnavailable("zz_unreg"))
        self.assertEqual((via_return.kind, via_return.reason),
                         (via_exc.kind, via_exc.reason))

    def test_registered_reasons_fall_back_as_before(self):
        for i, code in enumerate(("unavailable", "limited", "rate_limited",
                                  "quota_exhausted", "executor_missing")):
            with self.subTest(code=code):
                res = self._run(f"ok{i}", DefinitiveUnavailable(code))
                self.assertEqual(res.kind, "not_sent", (code, res))
                self.assertEqual(res.reason, code)
        res = self._run("ok-default", DefinitiveUnavailable())
        self.assertEqual(res.kind, "not_sent")
        res = self._run("ok-prefixed", DefinitiveUnavailable("limited:detail"))
        self.assertEqual((res.kind, res.reason), ("not_sent", "limited"))

    def test_registered_but_non_fallback_reason_still_blocked(self):
        res = self._run("auth", DefinitiveUnavailable("auth_expired"))
        self.assertEqual((res.kind, res.reason), ("blocked", "auth_expired"))

    def test_not_sent_and_rate_limited_classes_keep_their_fallback(self):
        res = self._run("ns", NotSent("preflight_failed"))
        self.assertEqual((res.kind, res.reason), ("not_sent", "not_sent"))
        res = self._run("rl", RateLimited("some free text"))
        self.assertEqual((res.kind, res.reason), ("not_sent", "limited"))


if __name__ == "__main__":
    unittest.main()
