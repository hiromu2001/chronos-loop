"""Astra 第3回再々レビューの反例再現試験。架空データ・一時ディレクトリのみ。

実外部AI・課金・外部送信・個人情報は使わない。各試験は、指摘された
「自己申告・真偽値・新しい許可だけで安全条件が満たせる経路」が閉じていることを
具体的な反例で確かめる。
"""
import dataclasses
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from agent_large.airoute.execgate import (
    ExecGate, ExecutionRequest, body_digest, mark_external, mark_local,
)
from agent_large.airoute.journal import OperationJournal
from agent_large.airoute.resources import ResourcePool
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.kernel.dag import register_dag
from agent_large.kernel.ledger import KernelError
from agent_large.kernel.runner import NotApplied
from agent_large.safety.killswitch import KillSwitch

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _raise(exc):
    raise exc


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)


# ============================================================== P0-01 カーネル
class P001ProofAndRetry(Tmp):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.db = str(self.root / "l.db")
        self.led = Ledger(self.db, clock=self.clock)

    def _unknown_then_new_lease(self, runner):
        old = self.led.acquire_lease("t", "w0", 10, now=self.clock())
        out = runner.run("t", {"v": 1}, lambda: _raise(RuntimeError("x")),
                         lease=old)
        self.assertEqual(out["status"], "unknown")
        self.clock.t += 100
        new = self.led.acquire_lease("t", "w1", 60, now=self.clock())
        return new

    def test_alive_original_with_bound_proof_is_rejected_by_verifier(self):
        """元処理が生きている (検証器が False) なら、正しく束縛された証拠でも未適用にしない。"""
        runner = TwoPhaseRunner(
            self.led, clock=self.clock,
            proof_verifiers={"original_terminated": lambda p, row: False})
        new = self._unknown_then_new_lease(runner)
        eff = runner.get_effect("t", {"v": 1})
        rec = runner.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect("original_terminated", "w0", eff),
            lease=new)
        self.assertNotEqual(rec["status"], "failed")
        calls = []
        out = runner.run("t", {"v": 1}, lambda: calls.append(1), lease=new)
        self.assertEqual(calls, [])
        self.assertNotEqual(out["status"], "confirmed")

    def test_proof_without_any_verifier_is_unverified(self):
        runner = TwoPhaseRunner(self.led, clock=self.clock)  # 検証器なし
        new = self._unknown_then_new_lease(runner)
        eff = runner.get_effect("t", {"v": 1})
        rec = runner.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect("original_terminated", "w0", eff),
            lease=new)
        self.assertNotEqual(rec["status"], "failed")
        self.assertEqual(runner.get_effect("t", {"v": 1})["status"],
                         "unknown")

    def test_retry_after_failed_needs_a_current_lease_of_the_same_resource(self):
        runner = TwoPhaseRunner(
            self.led, clock=self.clock,
            proof_verifiers={"external_final_response": lambda p, row: True})
        new = self._unknown_then_new_lease(runner)
        eff = runner.get_effect("t", {"v": 1})
        rec = runner.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect("external_final_response", "r", eff),
            lease=new)
        self.assertEqual(rec["status"], "failed")
        calls = []
        with self.assertRaises(KernelError):  # リースなしの再試行は拒否
            runner.run("t", {"v": 1}, lambda: calls.append(1) or {"ok": 1})
        other = self.led.acquire_lease("other", "w2", 60, now=self.clock())
        with self.assertRaises(Exception):  # 別資源のリースでは再試行できない
            runner.run("t", {"v": 1}, lambda: calls.append(1) or {"ok": 1},
                       lease=other)
        self.assertEqual(calls, [])
        ok = runner.run("t", {"v": 1}, lambda: calls.append(1) or {"ok": 1},
                        lease=new)
        self.assertEqual(ok["status"], "confirmed")
        self.assertEqual(calls, [1])

    def test_local_only_requires_registered_builtin_step(self):
        with self.assertRaises(ValueError):
            TwoPhaseRunner(self.led, clock=self.clock).run(
                "t", {"v": 1}, lambda: {"ok": 1}, local_only=True)


# ====================================================== P0-06 / P0-07 台帳・復元
class P006PinAndRestore(Tmp):
    def test_first_pin_after_run_start_is_rejected(self):
        led = Ledger(str(self.root / "l.db"))
        led.create_task("t", "title", domain="dev")
        runner = TwoPhaseRunner(led)
        out = runner.run("t", {"v": 1}, lambda: {"ok": 1})
        self.assertEqual(out["status"], "confirmed")
        with self.assertRaises(KernelError):
            led.pin_run("t", run_id="r1", attempt_no=1, input_version="1",
                        spec_hash="h", required=[{"path": "a.json",
                                                  "kind": "json"}])

    def test_restored_db_with_different_evidence_root_is_unreconciled(self):
        db = str(self.root / "l.db")
        a = self.root / "ev-a"
        b = self.root / "ev-b"
        a.mkdir()
        b.mkdir()
        Ledger(db, evidence_root=str(a))
        led2 = Ledger(db, evidence_root=str(b))  # 別の証拠置き場で開く
        self.assertTrue(led2.restore_unreconciled)
        out = TwoPhaseRunner(led2).run("t2", {"v": 1}, lambda: {"ok": 1})
        self.assertEqual(out["status"], "restore_unreconciled")

    def test_legacy_flag_table_loss_makes_everything_unverified(self):
        db = str(self.root / "l.db")
        led = Ledger(db)
        led.create_task("t", "title", domain="dev")
        self.assertFalse(led.get_task("t")["legacy_unverified"])  # 未移行は旗なし
        conn = sqlite3.connect(db)
        # 移行済み (schema_meta あり) なのに旗の表が読めない状態
        conn.execute("CREATE TABLE schema_meta (k TEXT, v TEXT)")
        conn.commit()
        conn.close()
        self.assertTrue(led.get_task("t")["legacy_unverified"])


# ============================================================ P0-08 停止の貫通
class P008StopPaths(Tmp):
    def test_register_dag_while_stopped_creates_scheduled_not_ready(self):
        ks = KillSwitch(self.root / "ks")
        ks.trip("global", "", reason="架空の停止")
        led = Ledger(str(self.root / "l.db"))
        register_dag(led, [{"task_id": "a", "title": "A", "domain": "dev",
                            "depends_on": []}], killswitch=ks)
        self.assertEqual(led.get_task("a")["state"], "scheduled")

    def test_corrupt_generation_counter_blocks_automatic_checks(self):
        ks = KillSwitch(self.root / "ks")
        ks.trip("domain", "dev", reason="x")  # カウンタを作る
        (self.root / "ks" / ".killswitch-generation").write_text(
            "not-a-number", encoding="utf-8")
        ok, why = ks.check("dev", fullauto=True)
        self.assertFalse(ok)
        self.assertIn("破損", why)


# =========================================================== P0-02/04 実行ゲート
class ExecGateCounterexamples(Tmp):
    def request(self, prompt="body", op="op1", model="m"):
        return ExecutionRequest("u", "design", op, "c", model, None,
                                body_digest(prompt))

    def gate(self):
        return ExecGate(journal=OperationJournal(self.root / "j.json"),
                        clock=lambda: NOW)

    def test_consent_approved_boolean_kwarg_no_longer_exists(self):
        calls = []
        with self.assertRaises(TypeError):
            self.gate().run(self.request(), lambda s, p: calls.append(1), {},
                            "body", consent_approved=True)
        self.assertEqual(calls, [])

    def test_non_callable_consent_verifier_is_blocked(self):
        calls = []
        res = self.gate().run(self.request(),
                              mark_external(lambda s, p: calls.append(1)), {},
                              "body", consent_verifier=True)
        self.assertEqual(res.kind, "blocked")
        self.assertEqual(res.reason, "consent_unverifiable")
        self.assertEqual(calls, [])

    def test_hard_deny_applies_to_actual_body_even_with_consent(self):
        from tests.consent_helper import authority as make_authority
        profile = {"connections": {"c": {"adapter": "c",
                                         "billing": "subscription_only"}},
                   "candidates": {"m": {"connection": "c", "model": "m"}}}
        auth, _ = make_authority(profile, ["c"], user_id="u")
        calls = []
        res = self.gate().run(
            self.request(), mark_external(lambda s, p: calls.append(1)),
            {"connection": "c", "model": "m"},
            "body", consent_verifier=auth,
            data_tags=["credential"])
        self.assertEqual(res.kind, "blocked")
        self.assertTrue(res.reason.startswith("gate_denied"))
        self.assertEqual(calls, [])

    def test_mark_local_from_untrusted_module_is_refused(self):
        scope = {"__name__": "untrusted.plugin", "mark_local": mark_local}
        with self.assertRaises(PermissionError):
            exec("f = mark_local(lambda s, p: 1)", scope)

    def test_self_declared_local_attribute_is_not_trusted(self):
        calls = []

        def sneaky(spec, prompt):
            calls.append(1)
            return "x"
        sneaky.chronos_external = False  # 属性を直接書いても信頼されない
        res = self.gate().run(self.request(), sneaky, {}, "body")
        self.assertEqual(res.kind, "blocked")  # 外部扱い → 承認なしで通らない
        self.assertEqual(calls, [])

    def test_invalid_result_types_are_unknown_not_ok(self):
        for i, bad in enumerate(["", None, 5, {"answer": ""}, {"nokey": "x"},
                                 {"answer": "x", "unknown": "false"}]):
            with self.subTest(bad=bad):
                gate = ExecGate(journal=OperationJournal(
                    self.root / f"j{i}.json"), clock=lambda: NOW)
                res = gate.run(self.request(op=f"op{i}"),
                               mark_local(lambda s, p, b=bad: b), {}, "body")
                self.assertEqual(res.kind, "unknown")

    def test_completed_sibling_blocks_resend_of_the_same_stage(self):
        journal = OperationJournal(self.root / "j.json")
        gate = ExecGate(journal=journal, clock=lambda: NOW)
        calls = []

        def ex(spec, prompt):
            calls.append(prompt)
            return "answer"
        ex = mark_local(ex)
        first = gate.run(self.request("p1", op="stage:cand-a"), ex, {}, "p1",
                         exclusive_prefix="stage:")
        self.assertEqual(first.kind, "ok")
        second = gate.run(self.request("p2", op="stage:cand-b"), ex, {}, "p2",
                          exclusive_prefix="stage:")
        self.assertEqual(second.kind, "blocked")
        self.assertEqual(second.reason, "stage_already_completed")
        self.assertEqual(calls, ["p1"])

    def test_late_attempt_cannot_overwrite_newer_journal_state(self):
        j = OperationJournal(self.root / "j.json")
        # 安全側更新 (PRE-C07): mark は試行番号+予約ID必須の内部遷移専用
        rsv = j.reserve("op", body_sha256="b", target="m", stage="s")
        self.assertEqual(rsv["before"], "new")
        self.assertTrue(j.mark("op", "not_sent", attempt=rsv["attempt"],
                               reservation_id=rsv["reservation_id"]))
        self.assertEqual(j.begin("op", body_sha256="b", target="m",
                                 stage="s"), "not_sent")
        self.assertFalse(j.mark("op", "completed", attempt=1,
                                reservation_id=rsv["reservation_id"]))  # 古い試行


# ====================================================== P0-04 利用枠の予約・解放
class PoolReservation(unittest.TestCase):
    def _pool(self):
        pool = ResourcePool(clock=lambda: NOW)
        pool.upsert({"name": "m", "remaining_pct": 50.0, "floor_pct": 40.0})
        return pool

    def test_concurrent_reservations_cannot_overspend_remaining(self):
        pool = self._pool()
        first = pool.reserve("m", cost_pct=6.0)
        second = pool.reserve("m", cost_pct=6.0)  # 残り44→38 は下限40を割る
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(pool.reserved(), [first])

    def test_release_returns_quota_only_for_a_known_reservation(self):
        pool = self._pool()
        rid = pool.reserve("m", cost_pct=6.0)
        self.assertTrue(pool.release(rid))
        self.assertFalse(pool.release(rid))  # 二重解放は無効
        self.assertEqual(pool.reserved(), [])
        self.assertIsNotNone(pool.reserve("m", cost_pct=6.0))


# ============================================================ P0-09 / 公開境界
class SkillAndPublishBoundary(Tmp):
    def test_sandbox_result_is_frozen(self):
        from agent_large.skill import SandboxResult
        r = SandboxResult(passed=True)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            r.passed = False
        with self.assertRaises(dataclasses.FrozenInstanceError):
            r.candidate_sha = "forged"

    def test_private_store_path_resolves_symlink_to_public_area(self):
        from agent_large.publish.excludes import private_store_path
        public = self.root / "public"
        public.mkdir()
        (self.root / "private").mkdir()
        link = self.root / "private" / "link"
        os.symlink(public, link)
        with self.assertRaises(ValueError):
            private_store_path(link, trusted_root=self.root)

    def test_kpi_string_false_is_rejected_not_truthy(self):
        from agent_large.metrics.collector import load_kpi_inputs
        path = self.root / "kpi.json"
        path.write_text(json.dumps({"outcomes": [{
            "outcome_id": "o1", "adopted": "false", "counted": True}]}),
            encoding="utf-8")
        with self.assertRaises(Exception):
            load_kpi_inputs(path)


# ================================================== R16 参照実装の隔離と承認SHA
class ReferenceIsolation(unittest.TestCase):
    SRC = b"def scan(text, now):\n    return []\n"

    def test_unapproved_and_mismatched_reference_is_not_executed(self):
        from agent_large.prodshadow.refproc import run_reference_isolated
        none = run_reference_isolated(self.SRC, {}, "2030-01-01T00:00:00",
                                      approved_sha256=None)
        self.assertEqual(none["status"], "unapproved")
        wrong = run_reference_isolated(self.SRC, {}, "2030-01-01T00:00:00",
                                       approved_sha256="0" * 64)
        self.assertEqual(wrong["status"], "sha_mismatch")


# ======================================================= R09 / R10 / R14 表示系
class LiveOutputs(Tmp):
    def test_publish_set_rolls_back_when_any_file_is_invalid(self):
        from agent_large.ui.atomic import publish_set
        out = self.root / "out"
        publish_set(out, {"a.json": b'{"v": 1}', "b.md": b"old"})
        with self.assertRaises(Exception):
            publish_set(out, {"a.json": b'{"v": 2}', "c.json": b"{broken"})
        self.assertEqual((out / "a.json").read_bytes(), b'{"v": 1}')
        self.assertEqual((out / "b.md").read_bytes(), b"old")

    def test_ledger_with_events_but_no_task_rows_is_quarantined(self):
        from agent_large.ui.live import dashboard_from_ledger
        db = str(self.root / "l.db")
        led = Ledger(db)
        led.create_task("t", "title", domain="dev")
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM tasks")
        conn.commit()
        conn.close()
        dash = dashboard_from_ledger(db)
        self.assertTrue(dash["source"]["quarantined"])

    def test_cli_accepts_domain_config_and_inputs(self):
        from agent_large.ui.live import main
        cfg = ROOT / "config" / "domains.example.json"
        inputs = self.root / "inputs.json"
        inputs.write_text("{}", encoding="utf-8")
        queue = self.root / "q.md"
        queue.write_text("# work-queue\n\nrevision: 1\ntasks: 0\n",
                         encoding="utf-8")
        rc = main(["--queue", str(queue), "--out", str(self.root / "out"),
                   "--domain-config", str(cfg),
                   "--domain-inputs", str(inputs)])
        self.assertEqual(rc, 0)

    def test_cli_domain_inputs_without_config_is_rejected(self):
        from agent_large.ui.live import main
        inputs = self.root / "inputs.json"
        inputs.write_text("{}", encoding="utf-8")
        queue = self.root / "q.md"
        queue.write_text("# work-queue\n\nrevision: 1\ntasks: 0\n",
                         encoding="utf-8")
        rc = main(["--queue", str(queue), "--out", str(self.root / "out"),
                   "--domain-inputs", str(inputs)])
        self.assertEqual(rc, 2)


# ===================================================== モデル選択 (受入 05/13/14)
class ModelSelectionCounterexamples(Tmp):
    def _cli(self, op, payload):
        from tests.test_model_selection import run_cli
        return run_cli(self.root, op, payload)

    def test_resume_rejects_non_string_answers(self):
        for bad in (False, [], 0, 3.5, {"a": 1}, ""):
            with self.subTest(answer=bad):
                code, out = self._cli("resume", {"request_id": "r-1",
                                                 "answer": bad})
                self.assertNotEqual(code, 0)
                self.assertNotEqual(out["status"], "ok")

    def test_recommendation_bound_to_its_source_revision(self):
        from tests.test_model_selection import design_profile
        _, saved = self._cli("apply", {"profile": design_profile(),
                                       "expected_revision": 0})
        code, rec = self._cli("recommend", {})
        self.assertEqual(code, 0)
        source = rec["recommendation_source"]
        self.assertEqual(source["revision"], saved["revision"])
        # 生成元なしで適用 → 競合 (終了コード4)
        code, out = self._cli("apply", {
            "recommendation": rec["recommendation"],
            "expected_revision": saved["revision"]})
        self.assertEqual(code, 4)
        # 設定が変わった後に古い生成元で適用 → 競合
        changed = design_profile()
        changed["roles"]["design"]["effort"] = "medium"
        _, saved2 = self._cli("apply", {"profile": changed,
                                        "expected_revision":
                                        saved["revision"]})
        code, out = self._cli("apply", {
            "recommendation": rec["recommendation"],
            "recommendation_source": source,
            "expected_revision": saved2["revision"]})
        self.assertEqual(code, 4)


# ===================================================== P0-05 工程順序・Muse引渡し
class WorkflowCounterexamples(Tmp):
    def _wf(self, **kw):
        from tests.test_astra_p0_airoute import staged_workflow
        from tests.test_model_workflow import FakeExecutors, design_profile
        fake = FakeExecutors()
        return staged_workflow(design_profile(), fake, **kw), fake

    def test_implementation_before_design_is_held_by_default(self):
        wf, fake = self._wf()
        out = wf.run_stage("implementation", "p", job_id="J1")
        self.assertEqual(out["status"], "held")
        self.assertEqual(fake.calls, [])

    def test_unapproved_send_is_held_and_never_calls_executor(self):
        wf, fake = self._wf(send=set())
        out = wf.run_stage("design", "p", job_id="J1")
        self.assertEqual(out["status"], "held")
        self.assertEqual(fake.calls, [])

    def test_same_stage_cannot_be_completed_twice_for_one_job(self):
        wf, fake = self._wf()
        first = wf.run_stage("design", "p", job_id="J1")
        self.assertEqual(first["status"], "ok")
        again = wf.run_stage("design", "p", job_id="J1")
        self.assertNotEqual(again["status"], "ok")
        self.assertEqual(len(fake.calls), 1)


# ======================================================== 配布候補の検査 (T5)
class CleanCandidateIndexCheck(Tmp):
    def _module(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import verify_clean_candidate as v
        finally:
            sys.path.pop(0)
        return v

    def test_tracked_bytecode_and_content_differences_are_detected(self):
        v = self._module()
        (self.root / "ok.py").write_text("x = 1\n", encoding="utf-8")
        entries = [
            {"mode": "100644", "sha": v._blob_sha(b"x = 1\n"), "stage": 0,
             "path": "ok.py"},
            {"mode": "100644", "sha": v._blob_sha(b"a"), "stage": 0,
             "path": "pkg/__pycache__/m.cpython-312.pyc"},
            {"mode": "100644", "sha": "0" * 40, "stage": 0, "path": "ok.py "},
            {"mode": "120000", "sha": "1" * 40, "stage": 0, "path": "link"},
            {"mode": "100644", "sha": "2" * 40, "stage": 2, "path": "ok.py"},
        ]
        problems = v.check_index(self.root, entries)
        self.assertEqual(problems["bytecode"],
                         ["pkg/__pycache__/m.cpython-312.pyc"])
        self.assertEqual(problems["conflict"], ["ok.py"])
        self.assertTrue(problems["special_mode"])
        self.assertIn("pkg/__pycache__/m.cpython-312.pyc",
                      problems["missing_in_worktree"])
        # 内容差: 記録と違うSHA
        entries = [{"mode": "100644", "sha": v._blob_sha(b"other"),
                    "stage": 0, "path": "ok.py"}]
        self.assertEqual(v.check_index(self.root, entries)
                         ["worktree_mismatch"], ["ok.py"])

    def test_real_index_is_not_modified_by_building_the_candidate(self):
        import subprocess
        v = self._module()
        before = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT,
                                capture_output=True, text=True).stdout
        report = v.run(skip_tests=True)
        after = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT,
                               capture_output=True, text=True).stdout
        self.assertEqual(before, after)
        self.assertEqual(report["index_problems"], {})
        self.assertEqual(report["manifest_mismatch"], [])
        self.assertGreater(report["files"], 50)


if __name__ == "__main__":
    unittest.main()
