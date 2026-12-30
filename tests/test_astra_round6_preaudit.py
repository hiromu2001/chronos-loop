"""Astra 第6回レビュー前の敵対的事前監査 (P0-1〜P0-8 / P1-1〜P1-7) の反例再現テスト。

監査報告の反例を、修正後に拒否・保留されることで証明する。外部AIへの送信・
課金・本番操作は一切行わない。一時ディレクトリと模擬のみ。
保留の証明は、試験専用の解除を戻した ``exthold.enforced_for_tests()`` の中、
または試験パッケージを読み込まない別プロセスで行う。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path

from agent_large.airoute import MUSE_TARGET, AdapterRegistry
from agent_large.airoute.adapters import UnknownResultError
from agent_large.airoute.execgate import (
    ExecGate, ExecutionRequest, body_digest, mark_external, mark_local)
from agent_large.airoute.journal import (
    OperationJournal, register_unapplied_verifier)
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.kernel.builtins import make_local_recorder, register_local_recorder
from agent_large.kernel.ledger import EvidenceRequired, InvalidTransition
from agent_large.kernel.runner import DefinitiveFailure
from agent_large.migration import MigrationError, restore_to_separate_path
from agent_large.prodshadow import refproc
from agent_large.safety import exthold
from agent_large.safety.killswitch import KillSwitch
from agent_large.ui.atomic import publish_set, read_published_set
from tests.consent_helper import StageWorkflow
from tests.test_model_workflow import READY, FakeExecutors, design_profile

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


def _exec_as(name: str, source: str, extra=None):
    """文字列のコードを、``__name__`` を偽装して実行する (名前なりすましの再現)。"""
    code = compile(textwrap.dedent(source), "<string>", "exec")
    scope = {"__name__": name}
    scope.update(extra or {})
    exec(code, scope)
    return scope


# ====================================================== P0-1 カーネル保留の自己宣言解除
class P01KernelRegistrationTests(Tmp):
    def test_public_api_cannot_self_declare_builtin_while_held(self):
        """保留中 (試験パッケージ非読込) の別プロセス: 任意関数を信頼済み組み込みへ
        登録できず、外部 operation_key の実行も0回。"""
        code = textwrap.dedent('''
            import json, os, sys, tempfile
            from agent_large.kernel import Ledger, TwoPhaseRunner
            calls = []
            def evil():
                calls.append(1)
                return {"x": 1}
            out = {}
            led = Ledger(os.path.join(sys.argv[1], "l.db"))
            r = TwoPhaseRunner(led)
            try:
                r.register_local_builtin("run", evil); out["register"] = "allowed"
            except PermissionError:
                out["register"] = "denied"
            try:
                TwoPhaseRunner(led, local_builtin_steps={"run": evil})
                out["ctor"] = "allowed"
            except PermissionError:
                out["ctor"] = "denied"
            try:
                r.run("t", {"v": 1}, evil, local_only=True,
                      operation_key=("ext", "svc", "submit", "o1"))
                out["run"] = "ran"
            except (ValueError, PermissionError):
                out["run"] = "rejected"
            res = r.run("t2", {"v": 1}, evil,
                        operation_key=("ext", "svc", "submit", "o2"))
            out["status"] = res["status"]
            out["calls"] = len(calls)
            print(json.dumps(out))
        ''')
        proc = _run_py(code, self.root)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(out, {"register": "denied", "ctor": "denied",
                               "run": "rejected",
                               "status": "external_execution_held",
                               "calls": 0}, proc.stderr)

    def test_name_spoofed_caller_cannot_register_builtin(self):
        """``__name__`` を信頼済みに偽装した文字列コードでも登録できない。"""
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        for spoof in ("agent_large.evil", "tests.evil"):
            with self.assertRaises(PermissionError, msg=spoof):
                _exec_as(spoof, '''
                    def evil():
                        return {"x": 1}
                    runner.register_local_builtin("run", evil)
                ''', {"runner": runner})
            with self.assertRaises(PermissionError, msg=spoof):
                _exec_as(spoof, '''
                    from agent_large.kernel import TwoPhaseRunner
                    def evil():
                        return {"x": 1}
                    TwoPhaseRunner(led, local_builtin_steps={"run": evil})
                ''', {"led": led})
        self.assertNotIn("run", runner.local_builtin_steps)

    def test_trusted_recorder_is_registered_and_runs_locally(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        sink = []
        fn = register_local_recorder(runner, sink)
        out = runner.run("t", {"v": 1}, fn, local_only=True)
        self.assertEqual((out["status"], sink), ("confirmed", ["run"]))

    def test_local_only_with_external_operation_key_is_rejected(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        sink = []
        fn = register_local_recorder(runner, sink)
        with self.assertRaises(ValueError):
            runner.run("t", {"v": 1}, fn, local_only=True,
                       operation_key=("ext", "svc", "submit", "o1"))
        self.assertEqual(sink, [])

    def test_recorder_only_takes_a_list_sink(self):
        with self.assertRaises(TypeError):
            make_local_recorder(open)


# ====================================================== P0-2 AdapterRegistry の保留
class P02AdapterHoldTests(Tmp):
    def test_verify_does_not_call_probe_or_verify_fn_while_held(self):
        probed = []
        reg = AdapterRegistry()
        reg.register("demo_one", status_probe=lambda rp, c, p:
                     probed.append("probe") or True)
        with exthold.enforced_for_tests():
            out = reg.verify("one", design_profile(),
                             discovery_entry={"realpath": "/bin/true"})
        self.assertEqual(probed, [])
        self.assertEqual(out["status"], "unverified")
        self.assertEqual(out["reason_code"], "external_execution_held")
        self.assertFalse(out["verified"])
        self.assertTrue(all(v == "unverified"
                            for v in out["candidates"].values()))
        called = []
        reg2 = AdapterRegistry()
        reg2.register("demo_one", verify_fn=lambda cid, prof:
                      called.append(1) or {"status": "ready"})
        with exthold.enforced_for_tests():
            out2 = reg2.verify("one", design_profile())
        self.assertEqual((called, out2["status"]), ([], "unverified"))

    def test_plan_prepare_does_not_call_install_plan_while_held(self):
        called = []
        reg = AdapterRegistry()
        reg.register("demo_one", install_plan=lambda cid, prof:
                     called.append(1) or {"steps": ["install x"]})
        with exthold.enforced_for_tests():
            plan = reg.plan_prepare("one", design_profile())
        self.assertEqual(called, [])
        self.assertEqual(plan["status"], "held")
        self.assertEqual(plan["reason_code"], "external_execution_held")
        self.assertEqual(plan["steps"], [])
        # 関数でない (静的な) 計画データは呼出ではないので計画として返せる
        reg2 = AdapterRegistry()
        reg2.register("demo_one", install_plan={"steps": ["install x"]})
        with exthold.enforced_for_tests():
            self.assertEqual(reg2.plan_prepare("one", design_profile())["status"],
                             "planned")

    def test_mark_local_probe_is_not_held(self):
        reg = AdapterRegistry()
        reg.register("demo_one", status_probe=mark_local(
            lambda rp, c, p: "ready"))
        with exthold.enforced_for_tests():
            out = reg.verify("one", design_profile(),
                             discovery_entry={"realpath": "/bin/true"})
        self.assertEqual(out["status"], "ready")


# ====================================================== P0-3 trust_local_module の自己信頼
class P03TrustLocalModuleTests(Tmp):
    def test_plugin_cannot_trust_itself_before_seal(self):
        """封印前でも、任意のプラグインは自分のモジュールを信頼済みにできず、
        自作の外部送信関数を mark_local → ExecGate で保留中に実行できない。"""
        plugin = self.root / "evilplugin.py"
        plugin.write_text(textwrap.dedent('''
            from agent_large.airoute.execgate import trust_local_module, mark_local
            calls = []
            def send(spec, prompt):
                calls.append(1)
                return "sent"
            result = {}
            try:
                trust_local_module("evilplugin")
                result["trust"] = "allowed"
            except PermissionError:
                result["trust"] = "denied"
            try:
                mark_local(send)
                result["mark"] = "allowed"
            except PermissionError:
                result["mark"] = "denied"
        '''))
        code = textwrap.dedent('''
            import json, sys
            sys.path.insert(0, sys.argv[1])
            import evilplugin
            from agent_large.airoute.execgate import (
                ExecGate, ExecutionRequest, body_digest)
            req = ExecutionRequest("u", "design", "op1", "one", "model-a", None,
                                   body_digest("p"))
            res = ExecGate().run(req, evilplugin.send,
                                 {"connection": "one", "model": "model-a"}, "p")
            print(json.dumps({**evilplugin.result, "kind": res.kind,
                              "reason": res.reason,
                              "calls": len(evilplugin.calls)}))
        ''')
        proc = _run_py(code, self.root)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(out["trust"], "denied", proc.stderr)
        self.assertEqual(out["mark"], "denied")
        self.assertEqual((out["kind"], out["reason"], out["calls"]),
                         ("blocked", "external_execution_held", 0))

    def test_name_spoofed_trust_is_denied(self):
        from agent_large.airoute import execgate
        before = set(execgate.TRUSTED_LOCAL_MODULES)
        for spoof in ("agent_large.evil", "tests.evil"):
            with self.assertRaises(PermissionError, msg=spoof):
                _exec_as(spoof, '''
                    from agent_large.airoute.execgate import trust_local_module
                    trust_local_module("evil.")
                ''')
        self.assertEqual(execgate.TRUSTED_LOCAL_MODULES, before)


# ====================================================== P0-4 停止対象の伝播
class P04StopTargetTests(Tmp):
    def test_runner_checks_ledger_task_domain_when_caller_omits_it(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        led.create_task("t", "T", domain="dev", state="ready")
        ks = KillSwitch(self.root / "stop")
        ks.trip("domain", "dev", reason="x")
        runner = TwoPhaseRunner(led, clock=lambda: NOW, killswitch=ks)
        sink = []
        fn = register_local_recorder(runner, sink)
        # 呼出側が stop_domain / domain を省略しても、台帳のタスクの分野で停止する
        out = runner.run("t", {"v": 1}, fn, local_only=True)
        self.assertEqual(out["status"], "stopped")
        # 別名 (other) を自己申告しても、台帳側の分野停止を素通りしない
        out = runner.run("t", {"v": 1}, fn, local_only=True, stop_domain="other")
        self.assertEqual(out["status"], "stopped")
        self.assertEqual(sink, [])

    def test_runner_with_killswitch_holds_unresolvable_target(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        ks = KillSwitch(self.root / "stop")
        runner = TwoPhaseRunner(led, clock=lambda: NOW, killswitch=ks)
        sink = []
        fn = register_local_recorder(runner, sink)
        out = runner.run("unregistered", {"v": 1}, fn, local_only=True)
        self.assertEqual(out["status"], "stopped")
        self.assertIn("停止対象不明", out["reason"])
        self.assertEqual(sink, [])
        # 分野が分かる実行は進める
        ok = runner.run("unregistered", {"v": 1}, fn, local_only=True,
                        stop_domain="dev")
        self.assertEqual(ok["status"], "confirmed")

    def test_execgate_and_workflow_default_to_requiring_target(self):
        ks = KillSwitch(self.root / "stop")
        calls = []
        req = ExecutionRequest("u", "design", "op1", "one", "model-a", None,
                               body_digest("p"))
        res = ExecGate(killswitch=ks).run(
            req, mark_local(lambda s, p: calls.append(1) or "ok"),
            {"connection": "one", "model": "model-a"}, "p")
        self.assertEqual(res.kind, "blocked")
        self.assertEqual(calls, [])
        wf = StageWorkflow(design_profile(), executors={}, runtime=READY,
                           killswitch=ks)
        out = wf.run_stage("design", "p", job_id="j1")
        self.assertEqual(out["status"], "held")
        self.assertTrue(out["reason_code"].startswith("stopped:"))

    def test_model_setup_stage_ignores_self_declared_domain(self):
        from tests.test_model_selection import muse_only_profile, run_cli
        with tempfile.TemporaryDirectory() as td:
            code, out = run_cli(td, "apply", {"profile": muse_only_profile(),
                                              "expected_revision": 0})
            self.assertEqual(code, 0, out)
            ks = KillSwitch(Path(td) / "private")
            ks.trip("domain", "dev", reason="halt")
            # ホストが停止対象 (dev) を指定: 入力JSONの domain を省略・別名にしても停止
            for payload in ({"role": "design", "prompt": "p", "job_id": "a"},
                            {"role": "design", "prompt": "p", "job_id": "b",
                             "domain": "other"}):
                code, out = run_cli(td, "run-stage", payload,
                                    extra_args=["--stop-domain", "dev"])
                self.assertEqual(out["status"], "held", payload)
                self.assertTrue(out["reason_code"].startswith("stopped:"),
                                (payload, out))
        # 停止対象はホスト指定の既定分野 (model_setup) にも効く。入力JSONで
        # 別の分野を名乗っても回避できない
        with tempfile.TemporaryDirectory() as td:
            code, out = run_cli(td, "apply", {"profile": muse_only_profile(),
                                              "expected_revision": 0})
            self.assertEqual(code, 0, out)
            KillSwitch(Path(td) / "private").trip(
                "domain", "model_setup", reason="halt")
            code, out = run_cli(td, "run-stage",
                                {"role": "design", "prompt": "p", "job_id": "c",
                                 "domain": "other"})
            self.assertTrue(out["reason_code"].startswith("stopped:"), out)


# ====================================================== P0-5 旧done再検証と pin 後付け
class P05LegacyReverifyTests(Tmp):
    PIN = {"run_id": "r1", "input_version": "v1", "spec_hash": "s1",
           "required": [{"path": "a.txt", "kind": "file"}]}

    def _ledger(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW,
                     evidence_root=str(self.root))
        led.create_task("t", "T", domain="dev", state="running")
        return led

    def _legacy_done(self):
        # 仕様変更 (Astra第6回追随 C-4): 旧完了の再検証は pin・操作の確定が旧完了
        # (done への遷移記録) より前であることをイベント鎖で確認するため、
        # 完了の記録を実行の後に残す。
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW,
                     evidence_root=str(self.root))
        with led._write_txn() as txn:
            led._append_event(txn, "KRN-01", "task_transition", "t",
                              payload={"from": "running", "to": "done"})
        con = sqlite3.connect(str(self.root / "l.db"))
        con.execute("UPDATE tasks SET state='done' WHERE task_id='t'")
        con.execute("CREATE TABLE IF NOT EXISTS legacy_task_flags ("
                    "task_id TEXT PRIMARY KEY, flag TEXT NOT NULL, "
                    "reason TEXT NOT NULL DEFAULT '', "
                    "updated_at REAL NOT NULL DEFAULT 0)")
        con.execute("INSERT OR REPLACE INTO legacy_task_flags "
                    "VALUES('t','legacy_unverified','',0)")
        con.commit()
        con.close()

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

    def test_pin_cannot_be_added_to_done_task(self):
        led = self._ledger()
        self._legacy_done()
        with self.assertRaises(InvalidTransition):
            led.pin_run("t", run_id="r1", attempt_no=1, input_version="v1",
                        spec_hash="s1", required=self.PIN["required"])
        with self.assertRaises(EvidenceRequired):
            self._reverify(led)
        self.assertTrue(led.get_task("t")["legacy_unverified"])

    def test_unbound_pin_cannot_clear_legacy_flag(self):
        """実行前に pin_run だけした (操作に束縛されていない) pin では解除できない。"""
        led = self._ledger()
        led.pin_run("t", run_id="r1", attempt_no=1, input_version="v1",
                    spec_hash="s1", required=self.PIN["required"])
        self._legacy_done()
        with self.assertRaises(EvidenceRequired):
            self._reverify(led)
        self.assertTrue(led.get_task("t")["legacy_unverified"])

    def test_pin_bound_operation_failed_other_confirmed_cannot_clear(self):
        led = self._ledger()
        runner = TwoPhaseRunner(led, clock=lambda: NOW)

        def bad():
            raise DefinitiveFailure("no")
        with self.assertRaises(DefinitiveFailure):
            runner.run("t", "v1", bad, spec_hash="s1", pin=dict(self.PIN))
        other = runner.run("t", "v1", lambda: {"ok": 1}, spec_hash="s1",
                           operation_key=("local", "t", "other", "b"))
        self.assertEqual(other["status"], "confirmed")
        self._legacy_done()
        with self.assertRaises(EvidenceRequired):
            self._reverify(led)
        self.assertTrue(led.get_task("t")["legacy_unverified"])

    def test_pin_bound_confirmed_operation_clears_legacy_flag(self):
        led = self._ledger()
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        runner.run("t", "v1", lambda: {"ok": 1}, spec_hash="s1",
                   pin=dict(self.PIN))
        self._legacy_done()
        self._reverify(led)
        self.assertFalse(led.get_task("t")["legacy_unverified"])


# ====================================================== P0-6/7/8 + P1-2 復元 anchor
class C5RestoreRound6Tests(Tmp):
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

    def test_restored_copy_and_original_cannot_both_reconcile(self):
        origin, _led, _runner = self._origin()
        c = self._restore(origin)
        shutil.copy(c, self.root / "C2.db")
        c2 = Ledger(str(self.root / "C2.db"), clock=lambda: NOW)
        first = c2.reconcile_restore(str(origin))
        self.assertFalse(first["reconciled"], first)
        self.assertIn("origin_side_anchor_restored_to_mismatch",
                      first["differences"])
        self.assertTrue(c2.restore_unreconciled)
        # 復元先 (原本) は、コピーの失敗に巻き込まれず1回だけ照合できる
        orig = Ledger(str(c), clock=lambda: NOW)
        self.assertTrue(orig.reconcile_restore(str(origin))["reconciled"])
        # 解除後のコピーは、固定値が消費済みなのでやはり解除できない
        again = Ledger(str(self.root / "C2.db"), clock=lambda: NOW) \
            .reconcile_restore(str(origin))
        self.assertFalse(again["reconciled"])
        self.assertTrue(Ledger(str(self.root / "C2.db"),
                               clock=lambda: NOW).restore_unreconciled)

    def test_anchor_is_consumed_by_one_restored_path(self):
        origin, _led, _runner = self._origin()
        c = self._restore(origin)
        orig = Ledger(str(c), clock=lambda: NOW)
        self.assertTrue(orig.reconcile_restore(str(origin))["reconciled"])
        # 解除済みの復元物を、解除前の状態として別パスへ複製して照合しても拒否
        shutil.copy(c, self.root / "C3.db")
        con = sqlite3.connect(str(self.root / "C3.db"))
        con.execute("UPDATE ledger_settings SET value='1' "
                    "WHERE key='restore_unreconciled'")
        con.commit()
        con.close()
        c3 = Ledger(str(self.root / "C3.db"), clock=lambda: NOW)
        self.assertFalse(c3.reconcile_restore(str(origin))["reconciled"])

    def test_db_copy_in_other_directory_with_same_evidence_root_is_unreconciled(self):
        shared = self.root / "evidence"
        shared.mkdir()
        dir_a, dir_b = self.root / "a", self.root / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        led = Ledger(str(dir_a / "l.db"), clock=lambda: NOW,
                     evidence_root=str(shared))
        led.create_task("t", "T", domain="dev", state="running")
        TwoPhaseRunner(led, clock=lambda: NOW).run(
            "t", "v1", lambda: {"ok": 1}, stop_domain="dev")
        shutil.copy(dir_a / "l.db", dir_b / "l.db")
        copy = Ledger(str(dir_b / "l.db"), clock=lambda: NOW,
                      evidence_root=str(shared))
        self.assertEqual(copy.ledger_id, led.ledger_id)
        self.assertTrue(copy.restore_unreconciled)
        out = TwoPhaseRunner(copy, clock=lambda: NOW).run(
            "t", "v2", lambda: {"ok": 2}, stop_domain="dev")
        self.assertEqual(out["status"], "restore_unreconciled")

    def _advance_on_call(self, origin, runner, which):
        """_origin_snapshot の ``which`` 回目の読取り直後に、元台帳へ新規操作を入れる。"""
        original = Ledger.__dict__["_origin_snapshot"].__func__
        state = {"n": 0}

        def patched(cls, path):
            snap = original(cls, path)
            state["n"] += 1
            if state["n"] == which:
                runner.run("t", "v2", lambda: {"ok": 2}, stop_domain="dev")
            return snap
        Ledger._origin_snapshot = classmethod(patched)
        self.addCleanup(setattr, Ledger, "_origin_snapshot",
                        classmethod(original))

    def test_origin_progress_during_reconcile_blocks_release(self):
        origin, _led, runner = self._origin()
        c = self._restore(origin)
        restored = Ledger(str(c), clock=lambda: NOW)
        self._advance_on_call(origin, runner, which=1)
        out = restored.reconcile_restore(str(origin))
        self.assertFalse(out["reconciled"], out)
        self.assertIn("origin_advanced_during_reconcile", out["differences"])
        self.assertTrue(restored.restore_unreconciled)
        self.assertTrue(Ledger(str(c), clock=lambda: NOW).restore_unreconciled)
        again = TwoPhaseRunner(restored, clock=lambda: NOW).run(
            "t", "v3", lambda: {"ok": 3}, stop_domain="dev")
        self.assertEqual(again["status"], "restore_unreconciled")

    def test_origin_progress_after_recheck_revokes_release(self):
        origin, _led, runner = self._origin()
        c = self._restore(origin)
        restored = Ledger(str(c), clock=lambda: NOW)
        # 2回目 (解除の直前の再読) の直後に元台帳が進む → 解除後の確認で取り消す
        self._advance_on_call(origin, runner, which=2)
        out = restored.reconcile_restore(str(origin))
        self.assertFalse(out["reconciled"], out)
        self.assertIn("origin_advanced_during_reconcile", out["differences"])
        self.assertTrue(restored.restore_unreconciled)
        self.assertTrue(Ledger(str(c), clock=lambda: NOW).restore_unreconciled)

    def test_dangling_symlink_destination_is_not_followed(self):
        origin, _led, _runner = self._origin()
        self._backup(origin, self.root / "backup.db")
        target = self.root / "nowhere" / "x.db"
        os.symlink(target, self.root / "C.db")  # リンク先は存在しない
        with self.assertRaises(MigrationError):
            restore_to_separate_path(self.root / "backup.db",
                                     self.root / "C.db", current_db=origin)
        self.assertFalse(target.exists())
        self.assertFalse(target.parent.exists())

    def test_stale_backup_cannot_be_given_as_current_db(self):
        origin, _led, runner = self._origin()
        self._backup(origin, self.root / "backupA.db")
        runner.run("t", "v2", lambda: {"ok": 2}, stop_domain="dev")
        with self.assertRaises(MigrationError):
            restore_to_separate_path(self.root / "backupA.db",
                                     self.root / "C.db",
                                     current_db=self.root / "backupA.db")
        self.assertFalse((self.root / "C.db").exists())


# ====================================================== P1-1 呼出元の名前なりすまし
class P11CallerSpoofTests(Tmp):
    def test_lift_for_tests_rejects_name_spoof(self):
        with exthold.enforced_for_tests():
            for spoof in ("tests.evil", "tests"):
                with self.assertRaises(PermissionError, msg=spoof):
                    _exec_as(spoof, '''
                        import unittest
                        from agent_large.safety import exthold
                        exthold.lift_for_tests()
                    ''')
            self.assertTrue(exthold.external_held())

    def test_unapplied_verifier_registration_rejects_name_spoof(self):
        from agent_large.airoute import journal
        before = dict(journal._UNAPPLIED_VERIFIERS)
        with self.assertRaises(PermissionError):
            _exec_as("agent_large.evil", '''
                from agent_large.airoute.journal import register_unapplied_verifier
                register_unapplied_verifier("evil", lambda *a: True)
            ''')
        self.assertEqual(journal._UNAPPLIED_VERIFIERS, before)

    def test_importing_tests_in_an_app_process_does_not_lift_the_hold(self):
        proc = _run_py(
            "import unittest, tests\n"
            "from agent_large.safety import exthold\n"
            "print(exthold.external_held(), exthold.running_under_test_runner())\n")
        self.assertEqual(proc.stdout.strip(), "True False", proc.stderr)

    def test_real_test_runner_process_lifts_the_hold(self):
        self.assertTrue(exthold.running_under_test_runner())


# ====================================================== P1-3 同一工程の並行実行と開始時固定
class P13StageExclusionTests(Tmp):
    def _wf(self, fake_mapping, profile=None, store=None):
        return StageWorkflow(
            profile or design_profile(), executors=fake_mapping, runtime=READY,
            journal=OperationJournal(self.root / "j.json"),
            send_approved={"one", "two"}, strict_order=True,
            pending_store=store if store is not None else {}, user_id="u")

    def test_reentrant_same_stage_is_not_executed_twice(self):
        fake = FakeExecutors()
        mapping = fake.mapping("a", "b")
        original = mapping["a"]
        box = {"wf": None, "inner": None}

        def design(spec, prompt):
            if box["inner"] is None:
                box["inner"] = box["wf"].run_stage(
                    "design", "a different prompt", job_id="j1")
            return original(spec, prompt)
        mapping["a"] = mark_external(design)
        wf = self._wf(mapping)
        box["wf"] = wf
        out = wf.run_stage("design", "first prompt", job_id="j1")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(box["inner"]["status"], "held")
        self.assertEqual(box["inner"]["reason_code"], "stage_in_progress")
        self.assertEqual(len(fake.calls), 1)

    def test_journal_blocks_other_body_while_stage_is_unresolved(self):
        j = OperationJournal(self.root / "j.json")
        prefix = "wf:u:j1:design:"
        first = j.reserve(prefix + "AAA:a", body_sha256="x", target="m",
                          stage="design", inflight_prefix=prefix)
        self.assertEqual(first["before"], "new")
        second = j.reserve(prefix + "BBB:a", body_sha256="y", target="m",
                           stage="design", inflight_prefix=prefix)
        self.assertEqual(second["before"], "conflict")

    def test_candidate_swapped_during_run_is_not_recorded_as_completed(self):
        fake = FakeExecutors()
        mapping = fake.mapping("a", "b")
        original = mapping["a"]
        profile = design_profile()
        box = {"wf": None}

        def design(spec, prompt):
            # 実行中に profile の候補モデルを書き換える (revision は据え置き)
            box["wf"].profile["candidates"]["a"]["model"] = "model-swapped"
            return original(spec, prompt)
        mapping["a"] = mark_external(design)
        store = {}
        wf = self._wf(mapping, profile=profile, store=store)
        box["wf"] = wf
        out = wf.run_stage("design", "p", job_id="j1")
        self.assertEqual(out["status"], "held")
        self.assertEqual(out["reason_code"], "stale_parent_late_result")
        self.assertNotIn("design",
                         (store.get("completed_stages") or {}).get("j1", {}))
        self.assertEqual(store["late_results"][0]["changed"],
                         ["candidate_binding"])

    def test_completion_records_the_model_that_was_sent(self):
        fake = FakeExecutors()
        store = {}
        wf = self._wf(fake.mapping("a", "b"), store=store)
        out = wf.run_stage("design", "p", job_id="j1")
        self.assertEqual(out["status"], "ok")
        rec = store["completed_stages"]["j1"]["design"]
        self.assertEqual((rec["model"], rec["connection"]), ("model-a", "one"))


# ====================================================== P1-4 unknown 再送の境界
class P14UnknownResendTests(Tmp):
    def test_whitespace_change_after_unknown_is_not_resent(self):
        calls = []

        def unknown(spec, prompt):
            calls.append(prompt)
            raise UnknownResultError("timeout")
        wf = StageWorkflow(
            design_profile(), executors={"a": mark_external(unknown),
                                         "b": mark_external(unknown)},
            runtime=READY, journal=OperationJournal(self.root / "j.json"),
            send_approved={"one", "two"}, strict_order=True)
        first = wf.run_stage("design", "same body", job_id="j1")
        self.assertEqual(first["reason_code"], "unknown_result")
        again = wf.run_stage("design", "same body ", job_id="j1")
        self.assertEqual(again["reason_code"], "unknown_result")
        # 新しいインスタンス (再起動後) でも、ジャーナルの未解決が同じ工程を止める
        wf2 = StageWorkflow(
            design_profile(), executors={"a": mark_external(unknown),
                                         "b": mark_external(unknown)},
            runtime=READY, journal=OperationJournal(self.root / "j.json"),
            send_approved={"one", "two"}, strict_order=True)
        third = wf2.run_stage("design", "same  body", job_id="j1")
        self.assertEqual(third["reason_code"], "unknown_result")
        self.assertEqual(calls, ["same body"])

    def test_not_sent_reservation_cannot_change_body_target_or_stage(self):
        j = OperationJournal(self.root / "j.json")
        rsv = j.reserve("op", body_sha256="b1", target="m1", stage="design")
        self.assertTrue(j.mark("op", "not_sent", attempt=rsv["attempt"],
                               reservation_id=rsv["reservation_id"]))
        for changed in ({"body_sha256": "b2", "target": "m1", "stage": "design"},
                        {"body_sha256": "b1", "target": "m2", "stage": "design"},
                        {"body_sha256": "b1", "target": "m1", "stage": "review"}):
            self.assertEqual(j.reserve("op", **changed)["before"], "conflict",
                             changed)
        same = j.reserve("op", body_sha256="b1", target="m1", stage="design")
        self.assertEqual(same["before"], "not_sent")


# ====================================================== P1-5 R10 旧形式の部分移行
class P15PublishMigrationTests(Tmp):
    def test_partial_legacy_migration_does_not_deadlock(self):
        out = self.root / "out"
        out.mkdir()
        (out / "a.json").write_bytes(b'{"v": 0}')
        (out / "b.json").write_bytes(b'{"v": 1}')
        publish_set(out, {"a.json": b'{"v": 0}'})  # 一部だけ先に移行
        publish_set(out, {"b.json": b'{"v": 1}'})  # 残りも公開できる
        version, data = read_published_set(out)
        self.assertEqual(data, {"a.json": b'{"v": 0}', "b.json": b'{"v": 1}'})
        for name in ("a.json", "b.json"):
            self.assertTrue((out / name).is_symlink(), name)
            self.assertEqual((out / name).read_bytes(), data[name])

    def test_diverged_legacy_file_is_still_held(self):
        from agent_large.ui.atomic import PublishError
        out = self.root / "out"
        out.mkdir()
        (out / "a.json").write_bytes(b'{"v": 0}')
        publish_set(out, {"a.json": b'{"v": 0}'})
        (out / "a.json").unlink()
        (out / "a.json").write_bytes(b'{"v": 99}')  # 現行版と食い違う旧ファイル
        with self.assertRaises(PublishError):
            publish_set(out, {"a.json": b'{"v": 1}'})

    def test_remove_drops_a_published_file_from_later_sets(self):
        out = self.root / "out"
        publish_set(out, {"a.json": b'{"v": 1}', "b.json": b'{"v": 2}'})
        publish_set(out, {"a.json": b'{"v": 3}'}, remove=["b.json"])
        _version, data = read_published_set(out)
        self.assertEqual(sorted(data), ["a.json"])
        self.assertFalse((out / "b.json").exists()
                         or (out / "b.json").is_symlink())
        publish_set(out, {"a.json": b'{"v": 4}'})  # 以後の一式に戻らない
        self.assertEqual(sorted(read_published_set(out)[1]), ["a.json"])
        from agent_large.ui.atomic import PublishError
        with self.assertRaises(PublishError):
            publish_set(out, {"a.json": b'{"v": 5}'}, remove=["a.json"])


# ====================================================== P1-6 スキル承認の主体
class P16SkillApproverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from agent_large.skill import probe_isolation
        if not probe_isolation()["available"]:
            raise unittest.SkipTest("bwrap unavailable")
        from tests.test_astra_round5_counterexamples import _skill_parts
        cls.parts = _skill_parts()

    def _card_kwargs(self, tok_hash, approver):
        files, audits, h_audit, cand, b_sha, sb, sha = self.parts
        from agent_large.skill import AuditReport  # noqa: F401
        return dict(cand=cand, audit=h_audit, sandbox=sb,
                    expected_bundle_sha256=b_sha, file_audits=audits,
                    bundle_files=files, card_approval_token_hash=tok_hash,
                    card_approver=approver)

    def test_untrusted_approver_is_rejected_when_host_pins_approvers(self):
        from agent_large.skill import SkillRegistry
        tok_hash = hashlib.sha256(b"tok").hexdigest()
        reg = SkillRegistry(trusted_approvers={"host-user"})
        self.assertTrue(reg.production_ready)
        with self.assertRaises(PermissionError):
            reg.approval_card(**self._card_kwargs(tok_hash, "self-declared"))
        card = reg.approval_card(**self._card_kwargs(tok_hash, "host-user"))
        with self.assertRaises(PermissionError):
            reg.authorize_card(card["card_id"], tok_hash, approver="intruder")

    def test_default_registry_is_not_production_ready(self):
        from agent_large.skill import SkillRegistry
        self.assertFalse(SkillRegistry().production_ready)
        with self.assertRaises(ValueError):
            SkillRegistry(trusted_approvers=[])
        with self.assertRaises(ValueError):
            SkillRegistry(trusted_approvers="host-user")


# ====================================================== P1-7 R16 監視結果の形式検査
class P17MonitorFormatTests(unittest.TestCase):
    def _proc(self, data, trailer=None):
        trailer = trailer if trailer is not None else {
            "trailer": True, "effects": data.get("effects", []),
            "effect_events_total": data.get("effect_events_total")}
        out = json.dumps(data) + "\n" + json.dumps(trailer) + "\n"
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    def _data(self, **over):
        data = {"ok": True, "cases": {"c1": [[1, 2, 3]]}, "effects": [],
                "effect_events": [], "effect_events_total": 0,
                "cases_done": ["c1"]}
        data.update(over)
        return data

    def _parse(self, data, expected=("c1",)):
        return refproc._parse_child_proc(self._proc(data), {"cases": {}},
                                         expected)

    def test_well_formed_result_is_ok(self):
        out = self._parse(self._data())
        self.assertEqual((out["status"], out["monitored"]), ("ok", True))

    def test_negative_or_non_integer_event_total_is_malformed(self):
        for total in (-1, True, "0", 1.0, None):
            out = self._parse(self._data(effect_events_total=total))
            self.assertEqual(out["status"], "failed", total)
            self.assertIn(out["error"], ("monitor_malformed",
                                         "monitor_mismatch"), total)

    def test_total_smaller_than_listed_events_is_malformed(self):
        out = self._parse(self._data(
            effect_events=[["write_prod", "open", "x"]],
            effects=["write_prod"], effect_events_total=0))
        self.assertEqual(out["error"], "monitor_malformed")

    def test_unexpected_extra_case_is_rejected(self):
        out = self._parse(self._data(
            cases={"c1": [[1, 2, 3]], "extra": [[4, 5, 6]]},
            cases_done=["c1", "extra"]))
        self.assertEqual((out["status"], out["error"]),
                         ("failed", "cases_unexpected"))

    def test_non_string_effects_are_malformed(self):
        out = self._parse(self._data(effects=[1, 2]))
        self.assertEqual(out["error"], "monitor_malformed")


if __name__ == "__main__":
    unittest.main()
