"""Astra 第4回最終レビュー必須修正の反例再現テスト (P0-01〜P0-09 / R09〜R16 / 受入14)。

外部AIへの送信・課金・本番操作は一切行わない。一時ディレクトリと模擬のみ。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_large.airoute import consent
from agent_large.airoute.adapters import (
    AdapterRegistry, ExecutorResult, UnknownResultError)
from agent_large.airoute.execgate import (
    ExecGate, ExecutionRequest, body_digest, mark_external, mark_local,
    trust_local_module)
from agent_large.airoute.journal import OperationJournal
from agent_large.airoute.profile import ProfileStore
from agent_large.airoute.resources import FileResourcePool, ResourcePool
from agent_large.airoute.workflow import StageWorkflow
from agent_large.kernel.ledger import (
    EvidenceRequired, InvalidTransition, KernelError, Ledger)
from agent_large.kernel.runner import (
    DefinitiveFailure, NotApplied, TwoPhaseRunner, compute_input_version)
from agent_large.metrics.kpi import aggregate_kpi
from agent_large.metrics.outcomes import (
    Evidence, NightOutcome, OutcomeKind, OutcomeVerdict)
from agent_large.migration import restore_to_separate_path
from agent_large.prodshadow import refproc, runner as shadow_runner
from agent_large.publish.excludes import private_store_path
from agent_large.safety.killswitch import KillSwitch
from agent_large.safety.tokens import ApprovalTokenStore
from agent_large.skill import (
    SkillCandidate, SkillRegistry, audit_source, bundle_digest,
    probe_isolation, SandboxTester)
from agent_large.ui.atomic import publish_set, read_published_set
from agent_large.ui.live import dashboard_from_ledger, dispatching_is_alive
from tests.consent_helper import authority as make_authority

NOW = 1_800_000_000.0


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


def _design_profile(rev=1):
    return {
        "schema_version": 1,
        "revision": rev,
        "allow_metered": False,
        "muse_only": False,
        "require_distinct_reviewer": True,
        "connections": {
            "one": {"adapter": "demo_one", "billing": "subscription_only",
                    "enabled": True},
            "two": {"adapter": "demo_two", "billing": "subscription_only",
                    "enabled": True},
        },
        "candidates": {
            "a": {"connection": "one", "model": "model-a", "enabled": True},
            "b": {"connection": "two", "model": "model-b", "enabled": True},
        },
        "roles": {
            "design": {"target": "a", "effort": "high", "mode": "manual",
                       "on_unavailable": "ask", "alternatives": []},
            "implementation": {"target": "a", "effort": "high",
                               "mode": "manual", "on_unavailable": "ask",
                               "alternatives": []},
            "review": {"target": "b", "effort": "high", "mode": "manual",
                       "on_unavailable": "ask", "alternatives": []},
        },
    }


# ============================================================ P0-01
class P001Round4Tests(Tmp):
    def test_original_terminated_alone_does_not_mark_external_not_applied(self):
        """外部操作は元処理の終了確認だけでは未適用確定にせず unknown を維持する。"""
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        runner = TwoPhaseRunner(
            led, clock=lambda: NOW,
            proof_verifiers={"original_terminated": lambda p, row: True})
        l1 = led.acquire_lease("res", "w1", 60, now=NOW)
        # 外部操作は承認・元資源・操作仕様が必須 (Astra第5回 C-1)
        store = ApprovalTokenStore(self.root / "tokens")
        action = {"action": "submit", "destination": "svc",
                  "payload": {"v": 1}}
        token = store.issue_for_action(action, "外部送信", now=NOW)
        res = runner.run("t1", "v1", lambda: (_ for _ in ()).throw(
            RuntimeError("dropped-after-accept")), lease=l1,
            operation_key=("ext", "svc", "submit", "o1"),
            gate_action=action, approval_store=store, approval_token=token,
            spec_hash="spec-submit-v1")
        self.assertEqual(res["status"], "unknown")
        eff = runner.get_effect("t1", "v1",
                                operation_key=("ext", "svc", "submit", "o1"))
        l2 = led.acquire_lease("res", "w2", 60, now=NOW + 61)
        rec = runner.reconcile(
            "t1", "v1",
            lambda: NotApplied.for_effect("original_terminated", "pid-gone", eff),
            lease=l2, operation_key=("ext", "svc", "submit", "o1"))
        self.assertFalse(rec["reconciled"])
        self.assertEqual(rec["status"], "unknown")

    def test_retry_after_definitive_failure_requires_newer_epoch(self):
        """直接 DefinitiveFailure 後でも、元の実行世代と同じリースでは再試行不可。"""
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        l1 = led.acquire_lease("res", "w1", 60, now=NOW)
        with self.assertRaises(DefinitiveFailure):
            runner.run("t1", "v1", lambda: (_ for _ in ()).throw(
                DefinitiveFailure("nope")), lease=l1)
        with self.assertRaises(KernelError):
            runner.run("t1", "v1", lambda: "ok", lease=l1)
        l2 = led.acquire_lease("res", "w2", 60, now=NOW + 61)
        out = runner.run("t1", "v1", lambda: "ok", lease=l2)
        self.assertEqual(out["status"], "confirmed")

    def test_local_only_checks_registered_callable_identity(self):
        """local_only は工程名だけでなく登録された組み込み関数の組も照合する。"""
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)

        def builtin_fn():
            return "safe"

        def impostor_fn():
            return "evil"

        runner = TwoPhaseRunner(
            led, clock=lambda: NOW,
            local_builtin_steps={"run": builtin_fn})
        with self.assertRaises(ValueError):
            runner.run("t1", "v1", impostor_fn, local_only=True)
        out = runner.run("t1", "v1", builtin_fn, local_only=True)
        self.assertEqual(out["status"], "confirmed")


# ============================================================ P0-02
class P002Round4Tests(Tmp):
    def test_callable_consent_verifier_is_rejected(self):
        """常に True を返す関数形式の consent_verifier では実行0回。"""
        calls = []
        gate = ExecGate(journal=OperationJournal(self.root / "j.json"),
                        clock=lambda: NOW)
        req = ExecutionRequest("u", "design", "op1", "one", "model-a", None,
                               body_digest("hello"))
        res = gate.run(req, mark_external(lambda s, p: calls.append(1) or "x"),
                       {"connection": "one", "model": "model-a"}, "hello",
                       consent_verifier=lambda r: True)
        self.assertEqual(res.kind, "blocked")
        self.assertEqual(res.reason, "consent_unverifiable")
        self.assertEqual(calls, [])

    def test_adapter_execute_rejects_mismatched_connection_and_missing_spec(self):
        """AdapterRegistry.execute は接続/アダプター不一致と仕様欠落を拒否。"""
        reg = AdapterRegistry()
        calls = []
        reg.register("demo_one",
                     mark_external(lambda s, p: calls.append(1) or "ok"))
        prof = _design_profile()
        auth, _ = make_authority(prof, ["one"], user_id="u")
        req_miss = ExecutionRequest("u", "design", "op1", "one", "model-a",
                                    None, body_digest("p"))
        # spec が空で connection/model 欠落
        r1 = reg.execute("demo_one", {}, "p", request=req_miss, profile=prof,
                         consent=auth,
                         gate=ExecGate(journal=OperationJournal(self.root / "j.json")))
        self.assertEqual(r1.status, "held")
        # 接続 two は demo_two なので demo_one 実行器と不一致
        r2 = reg.execute("demo_one", {"connection": "two", "model": "model-b"},
                         "p", profile=prof, consent=auth,
                         gate=ExecGate(journal=OperationJournal(self.root / "j2.json")))
        self.assertEqual(r2.status, "held")
        self.assertEqual(calls, [])

    def test_trust_local_module_is_sealed_after_execgate_init(self):
        ExecGate(clock=lambda: NOW)
        with self.assertRaises(PermissionError):
            trust_local_module("evil.plugin.")


# ============================================================ P0-03
class P003Round4Tests(Tmp):
    def test_connection_ready_is_not_broadcast_to_missing_candidates(self):
        """接続単位の ready は候補別応答が欠落した候補へ配布しない。"""
        prof = _design_profile()
        prof["candidates"]["a2"] = {"connection": "one", "model": "model-a2",
                                    "enabled": True}
        reg = AdapterRegistry()
        reg.register("demo_one", verify_fn=lambda cid, p: {
            "status": "ready", "candidates": {"a": "ready"}})
        out = reg.verify("one", prof)
        self.assertEqual(out["runtime"]["a"], "ready")
        self.assertEqual(out["runtime"]["a2"], "unverified")

        reg2 = AdapterRegistry()
        reg2.register("demo_one", verify_fn=lambda cid, p: {"status": "ready"})
        out2 = reg2.verify("one", prof)
        self.assertEqual(out2["runtime"]["a"], "unverified")
        self.assertEqual(out2["runtime"]["a2"], "unverified")

    def test_auth_session_mismatch_invalidates_ready_and_is_scrubbed(self):
        """auth_session 不一致で ready 失効し、verify 出力からも除去される。"""
        import scripts.model_setup as ms
        store = ProfileStore(self.root, "u1")
        prof = _design_profile()
        store.save(prof, expected_revision=0)
        consent.grant_consent(store, "auth_check", ["one"], prof, now=NOW)
        reg = AdapterRegistry()
        reg.register("demo_one", verify_fn=lambda cid, p: {
            "status": "ready", "candidates": {"a": "ready"},
            "auth_session": "sess-secret-1"})
        session_box = {"val": "sess-secret-1"}
        ctx = {
            "store": store, "root": self.root, "scope": "u1",
            "profile": __import__("agent_large.airoute.profile", fromlist=["x"]),
            "selection": __import__("agent_large.airoute.selection", fromlist=["x"]),
            "adapters": __import__("agent_large.airoute.adapters", fromlist=["x"]),
            "workflow": __import__("agent_large.airoute.workflow", fromlist=["x"]),
            "discovery": __import__("agent_large.airoute.discovery", fromlist=["x"]),
            "consent": consent, "registry": reg, "clock": lambda: NOW,
            "auth_session_provider": lambda conn, cand: session_box["val"],
        }
        out, code = ms._op_verify(ctx, {"connection_id": "one"})
        self.assertEqual(code, ms.EXIT_OK)
        self.assertNotIn("sess-secret-1", json.dumps(out))
        self.assertEqual(ms._runtime_map(ctx, prof).get("a"), "ready")
        # セッションが切り替わると ready が失効する
        session_box["val"] = "sess-other"
        self.assertNotEqual(ms._runtime_map(ctx, prof).get("a"), "ready")


# ============================================================ P0-04
class P004Round4Tests(Tmp):
    def test_reserve_returns_attempt_and_living_intent_cannot_be_reconciled(self):
        j = OperationJournal(self.root / "j.json", clock=lambda: NOW)
        r = j.reserve("op1", body_sha256="abc", target="m", stage="design")
        self.assertEqual(r["before"], "new")
        self.assertEqual(r["attempt"], 1)
        self.assertTrue(r["reservation_id"].startswith("rsv-"))
        ev = {"applied": False, "verified_by": "checker", "op_id": "op1",
              "attempt": 1, "body_sha256": "abc", "target": "m"}
        # 同一プロセス(生存中)の intent は解除されない
        self.assertFalse(j.reconcile("op1", "not_sent", evidence=ev, attempt=1,
                                     reservation_id=r["reservation_id"]))
        self.assertEqual(j.state("op1"), "intent")

    def test_contradictory_executor_results_become_unknown(self):
        for i, bad in enumerate((
                ExecutorResult(status="ok", answer="done", sent=False),
                ExecutorResult(status="unavailable", answer="done", sent=False),
                {"status": "ok", "answer": "done", "sent": False},
                {"status": "unavailable", "answer": "done", "sent": False})):
            with self.subTest(bad=bad):
                g = ExecGate(journal=OperationJournal(
                    self.root / f"j{i}.json"), clock=lambda: NOW)
                req = ExecutionRequest("u", "design", f"op{i}", "one",
                                       "model-a", None, body_digest("p"))
                res = g.run(req, mark_local(lambda s, p, r=bad: r),
                            {"connection": "one", "model": "model-a"}, "p")
                self.assertEqual(res.kind, "unknown")

    def test_shared_pool_does_not_double_count_reserved_cost(self):
        """残量10・費用10・下限0で予約後の事前確認が二重計上しない。"""
        prof = _design_profile()
        auth, _ = make_authority(prof, ["one"], user_id="u", clock=lambda: NOW)
        pool = ResourcePool([{"name": "one", "remaining_pct": 10.0,
                              "floor_pct": 0.0}], clock=lambda: NOW)
        calls = []
        wf = StageWorkflow(
            prof,
            executors={"a": mark_external(lambda s, p: calls.append(1) or "ok")},
            runtime={"a": "ready"}, send_approved=auth,
            journal=OperationJournal(self.root / "j.json", clock=lambda: NOW),
            pool=pool, cost_pct=10.0, user_id="u", now_fn=lambda: NOW,
            strict_order=True)
        out = wf.run_stage("design", "p", job_id="j1")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(pool.get("one").remaining_pct, 0.0)
        self.assertEqual(len(calls), 1)
        out2 = wf.run_stage("design", "p2", job_id="j2")
        self.assertEqual(out2["status"], "held")
        self.assertEqual(len(calls), 1)

    def test_untracked_resource_rejected_by_default(self):
        pool = ResourcePool(clock=lambda: NOW)
        d = pool.can_use("unknown-conn", cost_pct=1.0, now=NOW)
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason, "untracked_resource")

    def test_file_resource_pool_persists_reservations(self):
        p = self.root / "quota.json"
        pool1 = FileResourcePool(p, [{"name": "one", "remaining_pct": 10.0,
                                      "floor_pct": 0.0}], clock=lambda: NOW)
        rid = pool1.reserve("one", cost_pct=10.0)
        self.assertIsNotNone(rid)
        pool2 = FileResourcePool(p, clock=lambda: NOW)
        self.assertIsNone(pool2.reserve("one", cost_pct=1.0))
        self.assertTrue(pool2.release(rid))
        self.assertEqual(pool1.get("one").remaining_pct, 10.0)


# ============================================================ P0-05
class P005Round4Tests(Tmp):
    def test_design_v2_does_not_revive_old_implementation_v1(self):
        """設計v1→実装v1完了→設計v2発行・完了→実装v2なしでレビュー要求は保留。"""
        prof = _design_profile()
        for r in ("design", "implementation", "review"):
            prof["roles"][r]["target"] = "@muse"
        wf = StageWorkflow(prof, pending_store={}, user_id="u",
                           now_fn=lambda: NOW, strict_order=True)
        # v1: 設計・実装完了
        d1 = wf.run_stage("design", "design v1", job_id="job1")
        self.assertEqual(wf.resume_host_result(
            d1["handoff"]["request_id"], "d1-ok")["status"], "ok")
        i1 = wf.run_stage("implementation", "impl v1", job_id="job1")
        self.assertEqual(wf.resume_host_result(
            i1["handoff"]["request_id"], "i1-ok")["status"], "ok")
        # v2: 設計を新しい入力で再発行・完了 (実装v1は無効化される)
        d2 = wf.run_stage("design", "design v2", job_id="job1")
        self.assertEqual(wf.resume_host_result(
            d2["handoff"]["request_id"], "d2-ok")["status"], "ok")
        # 実装v2をやらなければレビューは解放されない
        rev = wf.run_stage("review", "review v2", job_id="job1")
        self.assertEqual(rev["status"], "held")
        self.assertEqual(rev["reason_code"], "earlier_stage_incomplete")

    def test_invalid_override_is_not_persisted(self):
        prof = _design_profile()
        store = {}
        wf = StageWorkflow(prof, pending_store=store, user_id="u",
                           now_fn=lambda: NOW, strict_order=True)
        out = wf.run_stage("design", "p", job_id="job1",
                           override="nonexistent-candidate")
        self.assertEqual(out["status"], "held")
        self.assertEqual(out["reason_code"], "unknown_candidate")
        self.assertNotIn("job_overrides", store)


# ============================================================ P0-06
class P006Round4Tests(Tmp):
    def test_future_attempt_no_cannot_attach_first_pin_after_execution(self):
        """pin なしで試行1実行・確定後、attempt_no=2 で初回 pin を後付けできない。"""
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        led.create_task("t1", "T1", domain="dev", state="running")
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        res = runner.run("t1", "v1", lambda: {"ok": True})
        self.assertEqual(res["status"], "confirmed")
        with self.assertRaises(InvalidTransition):
            led.pin_run("t1", run_id="r1", attempt_no=2,
                        input_version="v1", spec_hash="s1",
                        required=[{"path": "out.txt"}])

    def test_dict_input_version_must_match_pin(self):
        """辞書入力から計算した input_version も pin と厳密照合する。"""
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        led.create_task("t1", "T1", domain="dev", state="running")
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        payload = {"topic": "alpha"}
        wrong_ver = compute_input_version({"topic": "beta"})
        with self.assertRaises(ValueError):
            runner.run("t1", payload, lambda: {"ok": True},
                       pin={"run_id": "r1", "input_version": wrong_ver,
                            "spec_hash": "s1",
                            "required": [{"path": "out.txt"}]})


# ============================================================ P0-07
class P007Round4Tests(Tmp):
    def test_same_dir_restore_stays_blocked_and_rejects_self_reconcile(self):
        """同一ディレクトリへ別名復元しても未照合として実行拒否し、自己照合も拒否。"""
        origin_path = self.root / "origin.db"
        orig = Ledger(str(origin_path), clock=lambda: NOW)
        orig.create_task("t1", "T1", domain="dev", state="running")
        runner = TwoPhaseRunner(orig, clock=lambda: NOW)
        runner.run("t1", "v1", lambda: {"ok": True})
        backup_path = self.root / "backup.db"
        src = sqlite3.connect(str(origin_path))
        dst = sqlite3.connect(str(backup_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        restored_path = self.root / "restored.db"
        restore_to_separate_path(backup_path, restored_path,
                                 current_db=origin_path)
        restored = Ledger(str(restored_path), clock=lambda: NOW)
        self.assertTrue(restored.restore_unreconciled)
        r_runner = TwoPhaseRunner(restored, clock=lambda: NOW)
        out = r_runner.run("t1", "v2", lambda: {"ok": True})
        self.assertEqual(out["status"], "restore_unreconciled")
        # 自己照合は拒否される
        self_rec = restored.reconcile_restore(str(restored_path))
        self.assertFalse(self_rec["reconciled"])
        self.assertIn("self_origin", self_rec["differences"])
        # 正当な元台帳との一致照合後は永続的に再開可能
        ok_rec = restored.reconcile_restore(str(origin_path))
        self.assertTrue(ok_rec["reconciled"])
        reopened = Ledger(str(restored_path), clock=lambda: NOW)
        self.assertFalse(reopened.restore_unreconciled)


# ============================================================ P0-09
class P009Round4Tests(Tmp):
    def test_private_store_path_ignores_ancestor_above_repo(self):
        """公開リポジトリより上位の除外名だけで許可しない (trusted_root 指定)。"""
        trusted = self.root / "private_root"
        trusted.mkdir()
        outside = self.root / "private" / "public_out"
        outside.mkdir(parents=True)
        with self.assertRaises(ValueError):
            private_store_path(outside, "dialogue-logs", trusted_root=trusted)

    def test_approval_card_requires_file_audits_and_rechecks_bundle(self):
        if not probe_isolation()["available"]:
            self.skipTest("bwrap unavailable")
        files = {"mod.py": "def add(a, b):\n    return a + b\n"}
        audits = {p: audit_source(s, "MIT", ("fs:tmp",))
                  for p, s in files.items()}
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
        self.assertTrue(sb.passed)
        reg = SkillRegistry()
        # file_audits 省略は拒否
        with self.assertRaises(PermissionError):
            reg.approval_card(cand, h_audit, sb, expected_bundle_sha256=b_sha)
        # 個別トークンで固定
        tok = "card-secret-tok"
        tok_hash = hashlib.sha256(tok.encode()).hexdigest()
        card = reg.approval_card(
            cand, h_audit, sb, expected_bundle_sha256=b_sha,
            file_audits=audits, bundle_files=files,
            card_approval_token_hash=tok_hash, card_approver="test-user")
        # 有効化時の実ファイル改ざんは拒否
        with self.assertRaises(PermissionError):
            reg.activate("demo", tok, expected_sha=sha,
                         expected_bundle_sha256=b_sha,
                         card_id=card["card_id"],
                         bundle_files={"mod.py": "def add(a, b): return 999\n"})
        # 正しい実ファイル一式でのみ有効化できる
        act = reg.activate("demo", tok, expected_sha=sha,
                           expected_bundle_sha256=b_sha,
                           card_id=card["card_id"], bundle_files=files)
        self.assertEqual(act.status, "active")


# ============================================================ R09 / R10 / R11 / R13 / R16
class R09ToR16Round4Tests(Tmp):
    def test_r10_atomic_publish_switches_all_files_together(self):
        out = self.root / "dash"
        publish_set(out, {"dashboard.html": b"<h1>v1</h1>",
                          "dashboard.json": b'{"v":1}'})
        ver1, data1 = read_published_set(out)
        self.assertEqual(data1["dashboard.json"], b'{"v":1}')
        # 不正な JSON を渡した更新は失敗し、current は v1 のまま維持
        with self.assertRaises(Exception):
            publish_set(out, {"dashboard.html": b"<h1>v2</h1>",
                              "dashboard.json": b"{broken"})
        ver_after, data_after = read_published_set(out)
        self.assertEqual(ver_after, ver1)
        self.assertEqual(data_after["dashboard.html"], b"<h1>v1</h1>")
        # 正常更新は全ファイル同時に v2 へ切り替わる
        publish_set(out, {"dashboard.html": b"<h1>v2</h1>",
                          "dashboard.json": b'{"v":2}'})
        self.assertEqual((out / "dashboard.html").read_bytes(), b"<h1>v2</h1>")
        self.assertEqual((out / "dashboard.json").read_bytes(), b'{"v":2}')

    def test_r11_expired_dispatching_is_recovery_only_not_running(self):
        import time as _time
        past = _time.time() - 100.0
        db = self.root / "l.db"
        led = Ledger(str(db), clock=lambda: past)
        led.create_task("t1", "T1", domain="dev", state="running")
        led.acquire_lease("res", "w1", 10, now=past)
        # 直接期限切れ dispatching 行を作る (現在時刻より前に失効)
        with led._write_txn() as conn:
            conn.execute(
                "INSERT INTO effects(effect_key,task_id,input_version,status,"
                "attempts,epoch,created_at,updated_at,version,lease_resource)"
                " VALUES('ek1','t1','v1','dispatching',1,1,?,?,0,'res')",
                (past, past))
        dash = dashboard_from_ledger(db)
        self.assertFalse(any(l["loop_id"] == "t1"
                             for l in dash["overview"]["running_loops"]))
        self.assertTrue(any(a["kind"] == "recovery" and a["task_id"] == "t1"
                            for a in dash["overview"]["approvals"]))
        self.assertFalse(dispatching_is_alive(
            {"lease_resource": "res", "epoch": 1},
            {"res": (past + 10, 1)}, past + 100))

    def test_r13_conflicting_duplicate_verdicts_are_rejected(self):
        now = dt.datetime(2030, 1, 10, tzinfo=dt.timezone.utc)
        ev = Evidence("ref", "0" * 64, True)
        outcomes = [NightOutcome(
            outcome_id="o1", kind=OutcomeKind.DELIVERABLE,
            verified_at=now - dt.timedelta(days=10),
            evidence=ev,
            presented_at=now - dt.timedelta(days=10),
            adopted=True, adoption_evidence=True)]
        verdicts = [
            OutcomeVerdict("o1", True, ()),
            OutcomeVerdict("o1", False, ("dup",)),
        ]
        with self.assertRaises(ValueError):
            aggregate_kpi(outcomes=outcomes, verdicts=verdicts, now=now)

    def test_r16_refproc_rejects_any_nonzero_exit(self):
        class FakeProc:
            returncode = 2
            stdout = json.dumps({"ok": True, "cases": {}, "effects": []})
            stderr = "python error"
        out = refproc._parse_child_proc(FakeProc(), {"cases": {}, "effects": [],
                                                     "effect_events": []})
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["error"], "nonzero_exit:2")

    def test_r16_candidate_isolated_runs_in_bwrap(self):
        if not refproc.isolation_available():
            self.skipTest("bwrap unavailable")
        res = refproc.run_candidate_isolated(
            {"p1": "- t | ready | hello | next | x | - | -\n"},
            dt.datetime(2030, 1, 1, tzinfo=shadow_runner.LOCAL_TZ).isoformat())
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["effects"], [])
        self.assertIn("p1", res["cases"])


# ============================================================ 受入14
class Acceptance14Round4Tests(Tmp):
    def test_recommendation_source_binds_normalized_base_digest(self):
        import scripts.model_setup as ms
        store = ProfileStore(self.root, "u1")
        prof = _design_profile()
        ctx = {
            "store": store, "root": self.root, "scope": "u1",
            "profile": __import__("agent_large.airoute.profile", fromlist=["x"]),
            "selection": __import__("agent_large.airoute.selection", fromlist=["x"]),
            "adapters": __import__("agent_large.airoute.adapters", fromlist=["x"]),
            "workflow": __import__("agent_large.airoute.workflow", fromlist=["x"]),
            "discovery": __import__("agent_large.airoute.discovery", fromlist=["x"]),
            "consent": consent, "clock": lambda: NOW,
        }
        rec_out, code = ms._op_recommend(ctx, {"profile": prof})
        self.assertEqual(code, ms.EXIT_OK)
        src = rec_out["recommendation_source"]
        self.assertIn("base_digest", src)
        # 別の下書き(base)へ差し替えて apply すると競合拒否
        altered = _design_profile()
        altered["roles"]["design"]["target"] = "b"
        with self.assertRaises(ctx["profile"].RevisionConflict):
            ms._op_apply(ctx, {
                "profile": altered,
                "recommendation": rec_out["recommendation"],
                "recommendation_source": src,
            })


if __name__ == "__main__":
    unittest.main()
