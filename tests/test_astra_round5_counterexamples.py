"""Astra 第5回レビュー必須修正の反例再現テスト。

対象: 外部実行・正式シャドウ測定の保留 (C-1/C-2 公開範囲縮小) / C-3 開始時の親工程固定 /
C-4 pin と操作の一対一 / C-5 古いバックアップ復元 / C-6 個別スキル承認・Private Overlay /
停止対象 / R09 R10 R11 R16 / 受入14 / T20-T21。

外部AIへの送信・課金・本番操作は一切行わない。一時ディレクトリと模擬のみ。
保留の証明 (「全公開入口で実行0回・明示保留」) は、試験専用の解除を戻した
``exthold.enforced_for_tests()`` の中、または解除のない別プロセスで行う。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from agent_large.airoute import (
    MUSE_TARGET, AdapterRegistry, DialogueEngine, DialogueHeld, Participant,
    Router, default_policy)
from agent_large.airoute import consent
from agent_large.airoute.execgate import (
    ExecGate, ExecutionRequest, body_digest, mark_external, mark_local)
from agent_large.airoute.journal import OperationJournal
from agent_large.airoute.profile import ProfileStore
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.kernel.ledger import (
    EvidenceRequired, InvalidTransition, KernelError)
from agent_large.kernel.runner import DefinitiveFailure
from agent_large.migration import restore_to_separate_path
from agent_large.prodshadow import refproc
from agent_large.publish.excludes import private_store_path
from agent_large.safety import exthold
from agent_large.safety.killswitch import KillSwitch
from agent_large.safety.tokens import ApprovalTokenStore
from agent_large.skill import (
    SandboxTester, SkillCandidate, SkillRegistry, audit_source, bundle_digest)
from agent_large.ui.atomic import PublishError, publish_set, read_published_set
from tests.consent_helper import StageWorkflow
from tests.test_model_workflow import FakeExecutors, design_profile

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "model_setup.py"
NOW = 1_800_000_000.0
LOCAL_TZ = dt.timezone(dt.timedelta(hours=9))


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


def _run_py(code: str, *args) -> subprocess.CompletedProcess:
    """解除なし (試験パッケージを読み込まない) の別プロセスで実行する。"""
    prog = ("import sys; sys.path.insert(0, %r)\n" % str(ROOT)) + code
    return subprocess.run([sys.executable, "-I", "-B", "-c", prog, *map(str, args)],
                          capture_output=True, text=True, cwd=str(ROOT),
                          timeout=120)


# ====================================================== C-1/C-2 外部実行の保留
class ExternalExecutionHeldTests(Tmp):
    """全公開入口で実行0回・明示保留 (既定が未登録なだけの保留ではない)。"""

    def test_lift_and_restore_are_tests_only(self):
        proc = _run_py("from agent_large.safety import exthold\n"
                       "try:\n exthold.lift_for_tests()\n"
                       "except PermissionError:\n print('DENIED')\n"
                       "print(exthold.external_held())\n")
        self.assertIn("DENIED", proc.stdout)
        self.assertIn("True", proc.stdout)

    def test_hold_is_not_a_default_off_switch(self):
        # 保留は定数であり、環境変数・設定で解除できない
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c",
             "import sys; sys.path.insert(0, %r)\n"
             "from agent_large.safety import exthold\n"
             "print(exthold.external_held(), exthold.shadow_measurement_held())"
             % str(ROOT)],
            capture_output=True, text=True,
            env={"CHRONOS_EXTERNAL_EXECUTION": "1", "PATH": os.environ["PATH"]})
        self.assertEqual(proc.stdout.strip(), "True True")
        self.assertTrue(exthold.EXTERNAL_EXECUTION_HELD)

    def test_execgate_never_calls_external_executor(self):
        calls = []
        ex = mark_external(lambda s, p: calls.append(1) or "sent")
        journal = OperationJournal(self.root / "j.json")
        req = ExecutionRequest("u", "design", "op1", "one", "model-a", None,
                               body_digest("p"))
        with exthold.enforced_for_tests():
            res = ExecGate(journal=journal).run(
                req, ex, {"connection": "one", "model": "model-a"}, "p")
        self.assertEqual((res.kind, res.reason, res.called),
                         ("blocked", "external_execution_held", False))
        self.assertEqual(calls, [])
        self.assertFalse((self.root / "j.json").exists())  # 予約も書かない

    def test_undeclared_executor_is_external_and_held(self):
        calls = []
        req = ExecutionRequest("u", "design", "op1", "one", "model-a", None,
                               body_digest("p"))
        with exthold.enforced_for_tests():
            res = ExecGate().run(req, lambda s, p: calls.append(1) or "x",
                                 {"connection": "one", "model": "model-a"}, "p")
        self.assertEqual(res.reason, "external_execution_held")
        self.assertEqual(calls, [])

    def test_local_builtin_executor_is_not_held(self):
        calls = []
        req = ExecutionRequest("u", "design", "op1", "one", "model-a", None,
                               body_digest("p"))
        with exthold.enforced_for_tests():
            res = ExecGate().run(
                req, mark_local(lambda s, p: calls.append(1) or "ok"),
                {"connection": "one", "model": "model-a"}, "p")
        self.assertEqual((res.kind, calls), ("ok", [1]))

    def test_router_held_without_reservation_or_call(self):
        calls = []
        router = Router(default_policy(), clock=lambda: NOW,
                        executor=mark_external(
                            lambda spec, prompt: calls.append(1) or "x"))
        with exthold.enforced_for_tests():
            out = router.run("p", operation_id="op1")
        self.assertEqual(out.status, "held")
        self.assertEqual(out.hold_reason, "external_execution_held")
        self.assertEqual(calls, [])

    def test_dialogue_held_without_participant_call(self):
        calls = []
        engine = DialogueEngine(
            mark_external(lambda p, prompt: calls.append(1) or "x"))
        parts = [Participant("a", model_key="m1", role="designer"),
                 Participant("b", model_key="m2", role="critic")]
        with exthold.enforced_for_tests():
            with self.assertRaises(DialogueHeld) as cm:
                engine.run("topic", parts, rounds=1)
        self.assertEqual(cm.exception.reason, "external_execution_held")
        self.assertEqual(calls, [])

    def test_workflow_external_stage_held(self):
        fake = FakeExecutors()
        from tests.test_model_workflow import READY
        journal = OperationJournal(self.root / "j.json")
        wf = StageWorkflow(design_profile(), executors=fake.mapping("a", "b"),
                           runtime=READY, journal=journal,
                           send_approved={"one", "two"}, strict_order=True)
        with exthold.enforced_for_tests():
            out = wf.run_stage("design", "p", job_id="j1")
        self.assertEqual(out["status"], "held")
        self.assertEqual(out["reason_code"], "external_execution_held")
        self.assertEqual(fake.calls, [])
        self.assertFalse((self.root / "j.json").exists())

    def test_adapter_registry_execute_held(self):
        calls = []
        reg = AdapterRegistry()
        reg.register("demo_one", executor=mark_external(
            lambda spec, prompt: calls.append(1) or "x"))
        with exthold.enforced_for_tests():
            res = reg.execute("demo_one",
                              {"connection": "one", "model": "model-a"}, "p",
                              gate=ExecGate())
        self.assertEqual(res.reason_code, "external_execution_held")
        self.assertEqual(calls, [])

    def test_kernel_runner_held_for_external_and_unlabeled_functions(self):
        calls = []
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        with exthold.enforced_for_tests():
            for kwargs in (
                    {"external_effect": True},
                    {"operation_key": ("ext", "svc", "submit", "o1")},
                    {}):
                out = runner.run("t", {"v": 1}, lambda: calls.append(1),
                                 **kwargs)
                self.assertEqual(out["status"], "external_execution_held",
                                 kwargs)
        self.assertEqual(calls, [])
        # 台帳にも何も書かない
        self.assertEqual(led.read_snapshot()["effects"], [])

    def test_kernel_operation_key_without_gate_needs_approval_even_when_lifted(self):
        """反例: operation_key に外部操作を示す値、external_effect=False・gate なし。"""
        calls = []
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        out = runner.run("t", {"v": 1}, lambda: calls.append(1),
                         operation_key=("ext", "svc", "submit", "o1"))
        self.assertEqual(out["status"], "gate_required")
        self.assertEqual(calls, [])

    def test_kernel_external_operation_requires_resource_and_spec(self):
        calls = []
        store = ApprovalTokenStore(self.root / "tok")
        action = {"action": "publish", "destination": "public",
                  "payload": {"v": 1}}
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        token = store.issue_for_action(action, "公開", now=NOW)
        op = ("public", "t", "publish", "o1")
        out = runner.run("t", {"v": 1}, lambda: calls.append(1),
                         gate_action=action, approval_store=store,
                         approval_token=token, operation_key=op)
        self.assertEqual(out["status"], "external_resource_required")
        lease = led.acquire_lease("res", "w1", 60, now=NOW)
        out = runner.run("t", {"v": 1}, lambda: calls.append(1),
                         gate_action=action, approval_store=store,
                         approval_token=token, operation_key=op, lease=lease)
        self.assertEqual(out["status"], "external_spec_required")
        self.assertEqual(calls, [])  # どちらの不足でも関数を呼ばない
        self.assertEqual(store.pending_count(now=NOW), 1)  # 承認は消費しない

    def test_cli_run_stage_holds_even_with_injected_executors(self):
        from scripts import model_setup as ms
        root = self.root / "root"
        root.mkdir()
        prof = design_profile()
        calls = []
        ms.run_operation("apply", {"profile": prof, "expected_revision": 0},
                         root=root, scope="u")
        with exthold.enforced_for_tests():
            out, code = ms.run_operation(
                "run-stage",
                {"role": "implementation", "prompt": "x", "job_id": "j1"},
                root=root, scope="u",
                executors={"b": mark_external(
                    lambda s, p: calls.append(1) or "x")})
        self.assertEqual(code, ms.EXIT_HELD)
        self.assertEqual(out["reason_code"], "external_execution_held")
        self.assertEqual(out["result"]["called"], False)
        self.assertEqual(calls, [])

    def test_cli_process_run_stage_is_held_not_just_unregistered(self):
        root = self.root / "root"
        root.mkdir()
        payload = {"profile": design_profile(), "expected_revision": 0}
        for op, body in (("apply", payload),
                         ("run-stage", {"role": "implementation",
                                        "prompt": "x", "job_id": "j1"})):
            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), op, "--json", "--root",
                 str(root), "--scope", "u"], input=json.dumps(body),
                capture_output=True, text=True, cwd=str(ROOT))
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(out["reason_code"], "external_execution_held")

    def test_cli_verify_with_registry_is_held(self):
        from scripts import model_setup as ms
        root = self.root / "root"
        root.mkdir()
        ms.run_operation("apply", {"profile": design_profile(),
                                   "expected_revision": 0},
                         root=root, scope="u")
        reg = AdapterRegistry()
        probed = []
        reg.register("demo_one", verify_fn=lambda c, p: probed.append(1) or True)
        with exthold.enforced_for_tests():
            out, code = ms.run_operation(
                "verify", {"connection_id": "one"}, root=root, scope="u",
                host_consent=["auth_check:one"], registry=reg)
        self.assertEqual(code, ms.EXIT_HELD)
        self.assertEqual(out["reason_code"], "external_execution_held")
        self.assertEqual(probed, [])

    def test_public_quickstart_runs_with_hold(self):
        with tempfile.TemporaryDirectory() as out:
            proc = subprocess.run(
                [sys.executable, "-B", str(ROOT / "examples" / "quickstart.py"),
                 "--out", out], capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("external_execution_held", proc.stdout)

    def test_formal_shadow_measurement_is_held_and_exits_nonzero(self):
        from agent_large.prodshadow.runner import run_cycle
        from tests.test_prodshadow import QUEUE, STUB
        ops, state = self.root / "ops", self.root / "state"
        ops.mkdir()
        (ops / "work-queue.md").write_text(QUEUE, encoding="utf-8")
        (ops / "queue-advance.py").write_text(STUB, encoding="utf-8")
        sha = hashlib.sha256((ops / "queue-advance.py").read_bytes()).hexdigest()
        now = dt.datetime(2030, 1, 15, 20, 0, tzinfo=LOCAL_TZ)
        with exthold.enforced_for_tests():
            res = run_cycle(ops, state, now, approved_reference_sha256=sha)
        self.assertFalse(res.effects_measured)
        self.assertTrue(res.measurement_held)
        reasons = " | ".join(res.failure_reasons())
        self.assertIn("formal_shadow_measurement_held", reasons)
        self.assertIn("effects_not_measured", reasons)
        # 観測 (読取専用の比較) 自体は継続する
        self.assertEqual(res.shadow_matched, res.shadow_cases)
        self.assertTrue(res.prod_unchanged)


# ====================================================== C-2 同一操作の照合
class C2JournalTests(Tmp):
    def _gate(self, name="j.json"):
        return OperationJournal(self.root / name, clock=lambda: NOW)

    def test_changing_input_digest_alone_does_not_make_a_new_operation(self):
        """反例: 同じ本文で unknown 後、input_digest だけを変更して再送する。"""
        fake = FakeExecutors()
        from tests.test_model_workflow import READY
        journal = self._gate()
        wf = StageWorkflow(design_profile(), executors=fake.mapping("a", "b"),
                           runtime=READY, journal=journal,
                           send_approved={"one", "two"}, strict_order=False)
        # 送信後に結果不明にする実行器
        from agent_large.airoute import UnknownResultError

        def boom(spec, prompt):
            fake.calls.append((dict(spec), prompt))
            raise UnknownResultError("lost")
        wf.executors["a"] = mark_external(boom)
        first = wf.run_stage("design", "same body", job_id="j1",
                             input_digest="digest-1")
        self.assertEqual(first["reason_code"], "unknown_result")
        n = len(fake.calls)
        # 新しい WorkFlow (再起動) でも、input_digest だけの変更で再送しない
        wf2 = StageWorkflow(design_profile(),
                            executors={"a": mark_external(boom),
                                       "b": mark_external(boom)},
                            runtime=READY, journal=journal,
                            send_approved={"one", "two"}, strict_order=False)
        second = wf2.run_stage("design", "same body", job_id="j1",
                               input_digest="digest-2")
        self.assertEqual(second["reason_code"], "unknown_result")
        self.assertEqual(len(fake.calls), n)

    def test_unapplied_evidence_needs_registered_verifier_and_reservation(self):
        j = self._gate()
        r = j.reserve("op1", body_sha256="abc", target="m", stage="design")
        j.mark("op1", "unknown", error_type="X", attempt=r["attempt"],
               reservation_id=r["reservation_id"])
        ev = {"applied": False, "verified_by": "self-declared-checker",
              "op_id": "op1", "attempt": 1, "body_sha256": "abc", "target": "m",
              "reservation_id": r["reservation_id"]}
        # 自己申告の検証者名では未適用にできない
        with self.assertRaises(ValueError):
            j.resolve("op1", "not_sent", evidence=ev, attempt=1,
                      reservation_id=r["reservation_id"])
        # 予約IDなしの照合は拒否
        with self.assertRaises(ValueError):
            j.resolve("op1", "not_sent", evidence=ev, attempt=1)
        self.assertEqual(j.state("op1"), "unknown")
        # None を文字列化した根拠で完了にしない
        with self.assertRaises(ValueError):
            j.resolve("op1", "completed", evidence=None, attempt=1,
                      reservation_id=r["reservation_id"])
        # 信頼済みでない呼出は検証器を登録できない (別プロセス = 非信頼モジュール)
        run = _run_py(
            "from agent_large.airoute.journal import register_unapplied_verifier\n"
            "try:\n register_unapplied_verifier('x', lambda *a: True)\n"
            "except PermissionError:\n print('DENIED')\n")
        self.assertIn("DENIED", run.stdout, run.stderr)

    def test_unregistered_reason_code_is_not_a_fallback_reason(self):
        from agent_large.airoute import ExecutorResult
        j = self._gate()
        req = ExecutionRequest("u", "design", "op1", "one", "model-a", None,
                               body_digest("p"))
        res = ExecGate(journal=j).run(
            req, mark_local(lambda s, p: ExecutorResult(
                status="unavailable", sent=False,
                reason_code="made_up_reason_to_force_fallback")),
            {"connection": "one", "model": "model-a"}, "p")
        self.assertEqual(res.kind, "blocked")  # not_sent (代替可) にしない
        self.assertEqual(res.reason, "reason_unregistered")


# ====================================================== C-3 開始時の親工程固定
class C3StaleParentTests(Tmp):
    def test_late_implementation_result_after_design_v2_is_held(self):
        """設計v1完了→実装v1実行中にMuse設計v2が発行・完了→遅れて実装v1が返る。
        遅延結果は現行の実装として記録せず、レビューを解放しない。"""
        from tests.test_model_workflow import READY
        prof = design_profile()
        for role in ("design", "review"):
            prof["roles"][role]["target"] = MUSE_TARGET
            prof["roles"][role]["effort"] = None
        fake = FakeExecutors()
        mapping = fake.mapping("a", "b")
        original = mapping["b"]
        box = {"wf": None, "n": 0}

        def impl(spec, prompt):
            if box["n"] == 0:
                box["n"] = 1
                wf = box["wf"]
                d2 = wf.run_stage("design", "design v2", job_id="j1")
                self.assertEqual(d2["reason_code"], "pending_host")
                self.assertEqual(wf.resume_host_result(
                    d2["handoff"]["request_id"], "d2-ok")["status"], "ok")
            return original(spec, prompt)
        mapping["b"] = mark_external(impl)
        store = {}
        wf = StageWorkflow(prof, executors=mapping, runtime=READY,
                           journal=OperationJournal(self.root / "j.json"),
                           send_approved={"one", "two"}, strict_order=True,
                           pending_store=store, user_id="u")
        box["wf"] = wf
        d1 = wf.run_stage("design", "design v1", job_id="j1")
        self.assertEqual(wf.resume_host_result(
            d1["handoff"]["request_id"], "d1-ok")["status"], "ok")
        out = wf.run_stage("implementation", "impl v1", job_id="j1")
        self.assertEqual(out["status"], "held")
        self.assertEqual(out["reason_code"], "stale_parent_late_result")
        # 完了にも実装の実担当にも記録されない。遅延結果として別に残る。
        self.assertNotIn("implementation",
                         (store.get("completed_stages") or {}).get("j1", {}))
        self.assertEqual(store["late_results"][0]["role"], "implementation")
        review = wf.run_stage("review", "review", job_id="j1")
        self.assertEqual(review["status"], "held")
        self.assertEqual(review["reason_code"], "earlier_stage_incomplete")

    def test_ordinary_sequence_still_completes(self):
        from tests.test_model_workflow import READY
        fake = FakeExecutors()
        wf = StageWorkflow(design_profile(), executors=fake.mapping("a", "b"),
                           runtime=READY,
                           journal=OperationJournal(self.root / "j.json"),
                           send_approved={"one", "two"}, strict_order=True)
        for role in ("design", "implementation", "review"):
            out = wf.run_stage(role, f"{role} body", job_id="j1")
            self.assertEqual(out["status"], "ok", role)

    def test_strict_order_cannot_be_disabled_in_public_path(self):
        from tests.test_model_workflow import READY
        with exthold.enforced_for_tests():
            with self.assertRaises(ValueError):
                StageWorkflow(design_profile(), executors={}, runtime=READY,
                              strict_order=False)


# ====================================================== C-4 pin と操作の一対一
class C4PinOneToOneTests(Tmp):
    def _ledger(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW,
                     evidence_root=str(self.root))
        led.create_task("t", "T", domain="dev", state="running")
        return led

    def _evidence(self):
        (self.root / "a.txt").write_bytes(b"abc")
        return [{"path": str(self.root / "a.txt"), "kind": "file",
                 "verified": True, "size": 3,
                 "sha256": hashlib.sha256(b"abc").hexdigest(),
                 "task_id": "t", "run_id": "r1", "attempt_no": 1,
                 "input_version": "v1", "spec_hash": "s1"}]

    PIN = {"run_id": "r1", "input_version": "v1", "spec_hash": "s1",
           "required": [{"path": "a.txt", "kind": "file"}]}

    def test_pinned_operation_failed_other_operation_confirmed_cannot_complete(self):
        """操作Aが pin つきで失敗、同じ task/試行番号の別操作Bが pin なしで確定。
        Bの確定でAの pin を満たして done にできない。"""
        led = self._ledger()
        runner = TwoPhaseRunner(led, clock=lambda: NOW)

        def bad():
            raise DefinitiveFailure("no")
        with self.assertRaises(DefinitiveFailure):
            runner.run("t", "v1", bad, spec_hash="s1", pin=dict(self.PIN))
        other = runner.run("t", "v1", lambda: {"ok": 1}, spec_hash="s1",
                           operation_key=("local", "t", "other", "b"))
        self.assertEqual(other["status"], "confirmed")
        with self.assertRaises(EvidenceRequired):
            led.transition("t", "done", evidence=self._evidence())
        self.assertEqual(led.get_task("t")["state"], "running")
        self.assertEqual(led.list_evidence_records("t"), [])

    def test_pin_bound_to_one_operation_cannot_be_reused_by_another(self):
        led = self._ledger()
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        runner.run("t", "v1", lambda: {"ok": 1}, spec_hash="s1",
                   pin=dict(self.PIN))
        with self.assertRaises(InvalidTransition):
            runner.run("t", "v1", lambda: {"ok": 2}, spec_hash="s1",
                       pin=dict(self.PIN),
                       operation_key=("local", "t", "third", "c"))

    def test_the_pinned_operation_itself_completes(self):
        led = self._ledger()
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        runner.run("t", "v1", lambda: {"ok": 1}, spec_hash="s1",
                   pin=dict(self.PIN))
        done = led.transition("t", "done", evidence=self._evidence())
        self.assertEqual(done["state"], "done")


# ====================================================== C-5 古いバックアップ復元
class C5StaleRestoreTests(Tmp):
    def _backup(self, src, dst):
        a = sqlite3.connect(str(src))
        b = sqlite3.connect(str(dst))
        try:
            a.backup(b)
        finally:
            b.close()
            a.close()

    def _origin(self):
        origin = self.root / "origin.db"
        led = Ledger(str(origin), clock=lambda: NOW)
        led.create_task("t", "T", domain="dev", state="running")
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        runner.run("t", "v1", lambda: {"ok": 1})
        return origin, led, runner

    def test_old_backup_restore_cannot_reconcile_with_stale_or_progressed_origin(self):
        origin, led, runner = self._origin()
        self._backup(origin, self.root / "backupA.db")
        runner.run("t", "v2", lambda: {"ok": 2})  # 現行は A から進んだ B
        restore_to_separate_path(self.root / "backupA.db",
                                 self.root / "C.db", current_db=origin)
        restored = Ledger(str(self.root / "C.db"), clock=lambda: NOW)
        self.assertTrue(restored.restore_unreconciled)
        # 古い A 自身を「元台帳」として照合しても、復元時の現行 (B) と
        # 一致しないので成功にしない
        stale = restored.reconcile_restore(str(self.root / "backupA.db"))
        self.assertFalse(stale["reconciled"])
        self.assertIn("origin_head_mismatch", stale["differences"])
        # 進んだ現行 B と照合しても内容が違うので再開できない
        cur = restored.reconcile_restore(str(origin))
        self.assertFalse(cur["reconciled"])
        self.assertTrue(restored.restore_unreconciled)
        again = TwoPhaseRunner(restored, clock=lambda: NOW).run(
            "t", "v3", lambda: {"ok": 3})
        self.assertEqual(again["status"], "restore_unreconciled")

    def test_unanchored_copy_cannot_reconcile(self):
        origin, led, runner = self._origin()
        shutil.copy(origin, self.root / "copy.db")
        con = sqlite3.connect(str(self.root / "copy.db"))
        con.execute("UPDATE ledger_settings SET value='1' "
                    "WHERE key='restore_unreconciled'")
        con.commit()
        con.close()
        copy = Ledger(str(self.root / "copy.db"), clock=lambda: NOW)
        rec = copy.reconcile_restore(str(origin))
        self.assertFalse(rec["reconciled"])

    def test_restore_made_from_current_origin_reconciles_once(self):
        origin, led, runner = self._origin()
        self._backup(origin, self.root / "backup.db")
        restore_to_separate_path(self.root / "backup.db",
                                 self.root / "C.db", current_db=origin)
        restored = Ledger(str(self.root / "C.db"), clock=lambda: NOW)
        ok = restored.reconcile_restore(str(origin))
        self.assertTrue(ok["reconciled"], ok)
        self.assertFalse(
            Ledger(str(self.root / "C.db"), clock=lambda: NOW)
            .restore_unreconciled)
        # 元台帳と同一IDで並行実行しない (新しい台帳IDへ)
        self.assertNotEqual(restored.ledger_id, led.ledger_id)


# ====================================================== C-6 個別承認・Private Overlay
def _skill_parts():
    files = {"mod.py": "def add(a, b):\n    return a + b\n"}
    audits = {p: audit_source(s, "MIT", ("fs:tmp",)) for p, s in files.items()}
    harness = "import mod; assert mod.add(1, 2) == 3\n"
    h_audit = audit_source(harness, "MIT", ("fs:tmp",))
    sha = "a" * 40
    cand = SkillCandidate(
        name="demo", repo="o/r", sha=sha, license="MIT", stars=10,
        declared_permissions=("fs:tmp",), gap="g",
        burden_minutes_per_week=10, automation_rate=0.5)
    b_sha = bundle_digest(files)
    sb = SandboxTester(timeout=20).run_files(
        files, harness, audits, h_audit, candidate_sha=sha)
    return files, audits, h_audit, cand, b_sha, sb, sha


class C6SkillApprovalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from agent_large.skill import probe_isolation
        if not probe_isolation()["available"]:
            raise unittest.SkipTest("bwrap unavailable")
        cls.parts = _skill_parts()

    def test_common_token_hash_is_not_a_fallback(self):
        files, audits, h_audit, cand, b_sha, sb, sha = self.parts
        tok = "common-secret"
        reg = SkillRegistry(approval_token_hash=hashlib.sha256(
            tok.encode()).hexdigest())
        card = reg.approval_card(cand, h_audit, sb,
                                 expected_bundle_sha256=b_sha,
                                 file_audits=audits, bundle_files=files)
        with self.assertRaises(PermissionError):
            reg.activate("demo", tok, expected_sha=sha,
                         expected_bundle_sha256=b_sha,
                         card_id=card["card_id"], bundle_files=files)
        self.assertIsNone(reg.active("demo"))

    def test_card_token_requires_an_approver(self):
        files, audits, h_audit, cand, b_sha, sb, sha = self.parts
        reg = SkillRegistry()
        with self.assertRaises(Exception):
            reg.approval_card(
                cand, h_audit, sb, expected_bundle_sha256=b_sha,
                file_audits=audits, bundle_files=files,
                card_approval_token_hash=hashlib.sha256(b"t").hexdigest())

    def test_authorize_card_needs_issued_card_and_cannot_be_replaced(self):
        files, audits, h_audit, cand, b_sha, sb, sha = self.parts
        reg = SkillRegistry()
        with self.assertRaises(PermissionError):
            reg.authorize_card("ghost", "h" * 64, approver="u")
        tok_hash = hashlib.sha256(b"t1").hexdigest()
        card = reg.approval_card(
            cand, h_audit, sb, expected_bundle_sha256=b_sha,
            file_audits=audits, bundle_files=files,
            card_approval_token_hash=tok_hash, card_approver="tester")
        with self.assertRaises(PermissionError):
            reg.authorize_card(card["card_id"],
                               hashlib.sha256(b"t2").hexdigest(),
                               approver="tester")
        act = reg.activate("demo", "t1", expected_sha=sha,
                           expected_bundle_sha256=b_sha,
                           card_id=card["card_id"], bundle_files=files)
        self.assertEqual(act.status, "active")

    def test_active_and_rollback_return_copies(self):
        files, audits, h_audit, cand, b_sha, sb, sha = self.parts
        reg = SkillRegistry()
        card = reg.approval_card(
            cand, h_audit, sb, expected_bundle_sha256=b_sha,
            file_audits=audits, bundle_files=files,
            card_approval_token_hash=hashlib.sha256(b"t").hexdigest(),
            card_approver="tester")
        reg.activate("demo", "t", expected_sha=sha,
                     expected_bundle_sha256=b_sha, card_id=card["card_id"],
                     bundle_files=files)
        view = reg.active("demo")
        view.status = "tampered"
        view.sha = "0" * 40
        self.assertEqual(reg.active("demo").status, "active")
        self.assertEqual(reg.active("demo").sha, sha)


class C6PrivateOverlayTests(Tmp):
    def test_link_into_public_directory_is_refused_even_with_ancestor_root(self):
        """信頼ルートがリポジトリの祖先でも、公開側の実体へ解決される保存先は拒否。"""
        from agent_large.publish import excludes
        repo = Path(excludes._REPO_ROOT)
        trusted = repo.parent
        link = self.root / "dialogue-logs"
        link.symlink_to(repo / "agent_large")  # 公開コードの置き場
        with self.assertRaises(ValueError):
            private_store_path(link, "dialogue-logs", trusted_root=trusted)
        with self.assertRaises(ValueError):
            private_store_path(trusted / repo.name / "docs-out",
                               "dialogue-logs", trusted_root=trusted)

    def test_root_outside_repo_still_works(self):
        trusted = self.root / "priv"
        trusted.mkdir()
        got = private_store_path(trusted / "x", "dialogue-logs",
                                 trusted_root=trusted)
        self.assertTrue(str(got).startswith(str(trusted.resolve())))


# ====================================================== 停止対象の伝播
class StopTargetTests(Tmp):
    def test_unresolved_domain_is_held_when_target_required(self):
        ks = KillSwitch(self.root)
        ok, reason = ks.check(domain="", require_target=True)
        self.assertFalse(ok)
        self.assertIn("停止対象不明", reason)
        ok2, _ = ks.check(domain="dev", require_target=True)
        self.assertTrue(ok2)

    def test_router_with_killswitch_holds_without_domain(self):
        calls = []
        router = Router(default_policy(), clock=lambda: NOW,
                        killswitch=KillSwitch(self.root),
                        executor=mark_local(
                            lambda s, p: calls.append(1) or "ok"))
        out = router.run("p", operation_id="op1")
        self.assertNotEqual(out.status, "ok")
        self.assertEqual(calls, [])
        out2 = router.run("p", operation_id="op2", domain="dev", skill="s")
        self.assertEqual(calls, [1])
        self.assertEqual(out2.status, "ok")

    def test_global_stop_blocks_even_with_domain(self):
        ks = KillSwitch(self.root)
        ks.trip("global", reason="test")
        ok, _ = ks.check(domain="dev", require_target=True)
        self.assertFalse(ok)


# ====================================================== R09 R10 R11 R16
class R09R16Round5Tests(Tmp):
    def test_r09_unicode_space_only_queue_is_empty_and_quarantined(self):
        from agent_large.prodshadow.runner import run_cycle
        from tests.test_prodshadow import STUB
        ops, state = self.root / "ops", self.root / "state"
        ops.mkdir()
        (ops / "work-queue.md").write_text("\u3000\u3000\n\u00a0\n",
                                           encoding="utf-8")
        (ops / "queue-advance.py").write_text(STUB, encoding="utf-8")
        sha = hashlib.sha256((ops / "queue-advance.py").read_bytes()).hexdigest()
        from agent_large.prodshadow.runner import ShadowPreflightError
        with self.assertRaises(ShadowPreflightError):
            run_cycle(ops, state,
                      dt.datetime(2030, 1, 15, 20, 0, tzinfo=LOCAL_TZ),
                      approved_reference_sha256=sha)
        # 事前確認の後でキューが空白だけに差し替わっても、デコード後の
        # 空白判定で空として隔離する
        (ops / "work-queue.md").write_text("- t | ready | x | n | o | - | -\n",
                                           encoding="utf-8")
        from agent_large.prodshadow.runner import preflight_shadow
        pf = preflight_shadow(ops)
        (ops / "work-queue.md").write_text("\u3000\u3000\n",
                                           encoding="utf-8")
        res = run_cycle(ops, state,
                        dt.datetime(2030, 1, 15, 20, 0, tzinfo=LOCAL_TZ),
                        preflight=pf, approved_reference_sha256=sha)
        self.assertIn("empty_queue", res.queue_warnings)
        self.assertTrue(res.queue_quarantined)

    def test_r10_sigkill_during_publish_never_leaves_mixed_set(self):
        out = self.root / "dash"
        publish_set(out, {"a.txt": b"A1", "b.txt": b"B1"})
        script = (
            "import os, signal\n"
            "import agent_large.ui.atomic as at\n"
            "n = {'c': 0}\n"
            "real = os.replace\n"
            "def bomb(*a, **k):\n"
            "    n['c'] += 1\n"
            "    if n['c'] == int(os.environ['KILL_AT']):\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return real(*a, **k)\n"
            "os.replace = bomb\n"
            "at.publish_set(%r, {'a.txt': b'A2', 'b.txt': b'B2'})\n"
            % str(out))
        for kill_at in range(1, 7):
            with self.subTest(kill_at=kill_at):
                env = dict(os.environ, KILL_AT=str(kill_at))
                subprocess.run([sys.executable, "-I", "-B", "-c",
                                "import sys; sys.path.insert(0, %r)\n" % str(ROOT)
                                + script], env=env, capture_output=True)
                ver, data = read_published_set(out)
                pair = (data["a.txt"], data["b.txt"])
                self.assertIn(pair, [(b"A1", b"B1"), (b"A2", b"B2")])
                for name in ("a.txt", "b.txt"):
                    self.assertTrue((out / name).exists(), name)  # 宙づりなし
                # 次の更新は必ず成功し、同じ版へ揃う
                publish_set(out, {"a.txt": b"A1", "b.txt": b"B1"})
                self.assertEqual(read_published_set(out)[1]["a.txt"], b"A1")

    def test_r10_legacy_plain_files_migrate_without_mixed_view(self):
        out = self.root / "dash"
        out.mkdir()
        (out / "a.txt").write_bytes(b"old-a")
        (out / "b.txt").write_bytes(b"old-b")
        publish_set(out, {"a.txt": b"A", "b.txt": b"B"})
        _, data = read_published_set(out)
        self.assertEqual((data["a.txt"], data["b.txt"]), (b"A", b"B"))
        self.assertEqual((out / "a.txt").read_bytes(), b"A")

    def test_r11_alive_dispatching_counts_and_expired_does_not(self):
        row = {"lease_resource": "res", "epoch": 1}
        self.assertTrue(dispatching_alive(row, {"res": (NOW + 50, 1)}, NOW))
        self.assertFalse(dispatching_alive(row, {"res": (NOW - 1, 1)}, NOW))
        self.assertFalse(dispatching_alive(row, {"res": (NOW + 50, 2)}, NOW))
        self.assertFalse(dispatching_alive(row, {}, NOW))

    def _child(self, **over):
        eff = ["os.system"]
        rec = {"ok": True, "cases": {"c1": []}, "cases_done": ["c1"],
               "effects": [], "effect_events": [], "effect_events_total": 0}
        rec.update(over)
        trailer = {"trailer": True, "effects": rec.get("effects", []),
                   "effect_events_total": rec.get("effect_events_total", 0)}
        return rec, trailer

    def _proc(self, *records, rc=0):
        class P:
            returncode = rc
            stderr = ""
        P.stdout = "\n".join(json.dumps(r) for r in records)
        return P

    def test_r16_monitor_lost_trailer_and_case_checks(self):
        base = {"cases": {}, "effects": [], "effect_events": []}
        rec, trailer = self._child()
        ok = refproc._parse_child_proc(self._proc(rec, trailer), dict(base),
                                       ("c1",))
        self.assertEqual(ok["status"], "ok")
        self.assertTrue(ok["monitored"])
        lost = refproc._parse_child_proc(self._proc(rec), dict(base), ("c1",))
        self.assertEqual(lost["error"], "monitor_lost")
        mism = refproc._parse_child_proc(
            self._proc(rec, dict(trailer, effects=["net"],
                                 effect_events_total=1)), dict(base), ("c1",))
        self.assertEqual(mism["error"], "monitor_mismatch")
        self.assertIn("net", mism["effects"])
        trunc_rec, trunc_tr = self._child(effect_events_total=5,
                                          effects=["net"])
        trunc = refproc._parse_child_proc(self._proc(trunc_rec, trunc_tr),
                                          dict(base), ("c1",))
        self.assertEqual(trunc["error"], "effects_truncated")
        missing = refproc._parse_child_proc(self._proc(rec, trailer),
                                            dict(base), ("c1", "c2"))
        self.assertEqual(missing["error"], "case_missing")
        nocases_rec, nocases_tr = self._child(cases=None)
        nocases = refproc._parse_child_proc(
            self._proc(nocases_rec, nocases_tr), dict(base), ("c1",))
        self.assertEqual(nocases["error"], "cases_missing")
        notdone_rec, notdone_tr = self._child(cases_done=[])
        notdone = refproc._parse_child_proc(
            self._proc(notdone_rec, notdone_tr), dict(base), ("c1",))
        self.assertEqual(notdone["error"], "cases_mismatch")
        self.assertEqual(refproc._parse_child_proc(
            self._proc(rec, trailer, rc=9), dict(base))["error"],
            "nonzero_exit:9")


# ====================================================== 受入14 / T20 / T21
class AcceptanceAndPlanTests(Tmp):
    def _ctx(self):
        import importlib
        store = ProfileStore(self.root, "u1")
        mods = {n: importlib.import_module(f"agent_large.airoute.{n}")
                for n in ("profile", "selection", "adapters", "workflow",
                          "discovery")}
        return {"store": store, "root": self.root, "scope": "u1",
                "consent": consent, "clock": lambda: NOW, **mods}

    def test_apply_from_recommendation_requires_base_digest(self):
        import scripts.model_setup as ms
        ctx = self._ctx()
        rec_out, _ = ms._op_recommend(ctx, {"profile": design_profile()})
        rec = rec_out["recommendation"]
        src = dict(rec_out["recommendation_source"])
        self.assertIn("base_digest", src)
        for broken in ({}, {k: v for k, v in src.items()
                            if k != "base_digest"}, dict(src, base_digest="")):
            with self.subTest(source=broken):
                with self.assertRaises(ctx["profile"].RevisionConflict):
                    ms._op_apply(ctx, {"profile": design_profile(),
                                       "recommendation": rec,
                                       "recommendation_source": broken})
        with self.assertRaises(ctx["profile"].RevisionConflict):
            ms._op_apply(ctx, {"profile": design_profile(),
                               "recommendation": rec})

    def test_plan_reports_unsupported_effort_as_unavailable(self):
        from scripts import model_setup as ms
        root = self.root / "root"
        root.mkdir()
        ms.run_operation("apply", {"profile": design_profile(),
                                   "expected_revision": 0},
                         root=root, scope="u")
        reg = AdapterRegistry()
        reg.register("demo_one", supported_efforts=("low",))
        reg.register("demo_two", supported_efforts=("low", "medium"))
        out, _ = ms.run_operation(
            "plan", {}, root=root, scope="u", registry=reg,
            runtime={"a": "ready", "b": "ready"})
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("unsupported_effort", text)
        ready = out.get("ready_roles") or out.get("ready") or []
        self.assertNotIn("design", ready)

    def test_plan_applies_job_override_before_computing_ready(self):
        from scripts import model_setup as ms
        root = self.root / "root"
        root.mkdir()
        ms.run_operation("apply", {"profile": design_profile(),
                                   "expected_revision": 0},
                         root=root, scope="u")
        out, code = ms.run_operation(
            "plan", {"job_id": "j-none"}, root=root, scope="u",
            runtime={"a": "ready", "b": "ready"})
        self.assertIn(code, (ms.EXIT_OK, ms.EXIT_HELD))
        self.assertNotEqual(out.get("reason_code"), "invalid")


from agent_large.ui.live import dispatching_is_alive as dispatching_alive  # noqa: E402


if __name__ == "__main__":
    unittest.main()
