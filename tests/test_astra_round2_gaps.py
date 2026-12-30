"""Astra再レビュー(2026-12-30) 必須修正 第2回の追加試験。架空データのみ。

P0-01 未適用証明の束縛 / P0-02 承認の全体束縛 / P0-03 確認状態の範囲 /
P0-04 結果型の正規化 / P0-05 工程順・VM識別 / P0-06 証拠仕様の固定 /
P0-07 旧操作 / P0-08 停止 / P0-09 公開除外・スキルSHA / R16 / T20〜T21 /
バイトコード不在検査スクリプト。外部送信・課金・実AI呼出なし。
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from agent_large.airoute import (
    MUSE_TARGET, AdapterRegistry, ExecutorResult, Router,
    default_policy,
)
from agent_large.airoute.adapters import (
    DefinitiveUnavailable, NotSent, UnknownResultError, safe_reason_code,
)
from agent_large.airoute.execgate import (
    ExecGate, ExecutionRequest, bind_request, body_digest, mark_external,
    mark_local,
)
from agent_large.airoute.journal import OperationJournal
from agent_large.airoute.profile import execution_plan
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.kernel.ledger import (
    EvidenceRequired, InvalidTransition, KernelError,
)
from agent_large.kernel.runner import NotApplied, _legacy_key
from agent_large.safety.killswitch import KillSwitch
from agent_large.safety.tokens import ApprovalTokenStore, action_binding
from tests.consent_helper import StageWorkflow, authority
from tests.test_model_workflow import (
    SEND_APPROVED, FakeExecutors, design_profile,
)

NOW = 1_800_000_000.0
# 直接ゲート試験用: 実際の許可保存先を読む照合器と、接続・モデルを持つ仕様 (P0-02)
_GATE_PROFILE = {"connections": {"c": {"adapter": "ad",
                                       "billing": "subscription_only"}}}
CONSENT, CONSENT_STORE = authority(_GATE_PROFILE)
SPEC = {"connection": "c", "model": "m"}
ROOT = Path(__file__).resolve().parents[1]


class Tmp(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.root = Path(self._t.name)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _raise(exc):
    raise exc


# =============================================================== P0-01
class P001Binding(Tmp):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.led = Ledger(str(self.root / "l.db"), clock=self.clock)
        # 安全側更新 (PRE-C01): local_only は登録済み実関数と同一の場合だけ
        def local_fn():
            raise RuntimeError("x")
        self.local_fn = local_fn
        self.r = TwoPhaseRunner(self.led, clock=self.clock,
                                local_builtin_steps={"run": local_fn})

    def _unknown(self, task="t", local_only=False, with_lease=True, **kw):
        lease = (self.led.acquire_lease(task, "old", 10, now=self.clock())
                 if with_lease else None)
        fn = self.local_fn if local_only else \
            (lambda: _raise(RuntimeError("x")))
        self.r.run(task, {"v": 1}, fn,
                   lease=lease, local_only=local_only, **kw)
        self.clock.t += 100
        return self.led.acquire_lease(task, "new", 60, now=self.clock())

    def test_unbound_operation_cannot_be_declared_not_applied(self):
        self._unknown(with_lease=False)
        new = self.led.acquire_lease("anything", "n", 60, now=self.clock())
        eff = self.r.get_effect("t", {"v": 1})
        rec = self.r.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect("original_terminated", "x", eff),
            lease=new)
        self.assertFalse(rec["reconciled"])
        self.assertEqual(rec["status"], "unknown")
        self.assertEqual(rec["reason"], "resource_not_bound")

    def test_unbound_unknown_without_lease_stays_unknown_for_negative(self):
        self._unknown(with_lease=False)
        eff = self.r.get_effect("t", {"v": 1})
        rec = self.r.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect("original_terminated", "x", eff))
        self.assertFalse(rec["reconciled"])
        self.assertEqual(rec["reason"], "resource_not_bound")
        # 適用済みの確認 (再実行につながらない) は資源に関係なく通る
        ok = self.r.reconcile("t", {"v": 1}, lambda: (True, {"id": 1}))
        self.assertEqual(ok["status"], "confirmed")

    def test_local_only_declaration_allows_artifact_absent_proof(self):
        new = self._unknown(local_only=True)
        eff = self.r.get_effect("t", {"v": 1})
        self.assertEqual(eff["locality"], "local_only")
        rec = self.r.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect("local_artifact_absent", "gone", eff),
            lease=new)
        self.assertEqual(rec["status"], "failed")

    def test_external_final_response_needs_a_registered_verifier(self):
        new = self._unknown()
        eff = self.r.get_effect("t", {"v": 1})
        proof = lambda: NotApplied.for_effect(  # noqa: E731
            "external_final_response", "resp-1", eff)
        self.assertFalse(self.r.reconcile("t", {"v": 1}, proof,
                                          lease=new)["reconciled"])
        denied = TwoPhaseRunner(self.led, clock=self.clock, proof_verifiers={
            "external_final_response": lambda p, row: False})
        rec = denied.reconcile("t", {"v": 1}, proof, lease=new)
        self.assertEqual(rec["reason"], "proof_unverified")
        allowed = TwoPhaseRunner(self.led, clock=self.clock, proof_verifiers={
            "external_final_response": lambda p, row: p.ref == "resp-1"})
        self.assertEqual(allowed.reconcile("t", {"v": 1}, proof,
                                           lease=new)["status"], "failed")

    def test_old_generation_lease_cannot_reconcile_or_retry(self):
        new = self._unknown()
        stale_epoch = new.epoch
        self.clock.t += 100
        newer = self.led.acquire_lease("t", "newer", 60, now=self.clock())
        self.assertGreater(newer.epoch, stale_epoch)
        eff = self.r.get_effect("t", {"v": 1})
        # 旧世代・失効リースでは、未適用の証明が検証できず failed にならない
        rec = self.r.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect("original_terminated", "x", eff),
            lease=new)
        self.assertFalse(rec["reconciled"])
        self.assertEqual(rec["reason"], "proof_unverified")
        # 適用済みの書込も、旧世代は変更0で拒否される (fencing)
        with self.assertRaises(KernelError):
            self.r.reconcile("t", {"v": 1}, lambda: (True, {"id": 1}),
                             lease=new)
        self.assertEqual(self.r.get_effect("t", {"v": 1})["status"], "unknown")

    def test_proof_with_wrong_origin_epoch_is_rejected(self):
        new = self._unknown()
        eff = self.r.get_effect("t", {"v": 1})
        rec = self.r.reconcile(
            "t", {"v": 1},
            lambda: NotApplied.for_effect(
                "original_terminated", "x", eff | {"epoch": eff["epoch"] + 5}),
            lease=new)
        self.assertEqual(rec["reason"], "proof_target_mismatch")


# =============================================================== P0-02
class P002FullBinding(Tmp):
    def setUp(self):
        super().setUp()
        self.store = ApprovalTokenStore(self.root / "tok")
        self.calls = []

        def executor(spec, prompt):
            self.calls.append(prompt)
            return "answer"
        self.executor = mark_external(executor)

    def router(self):
        return Router(default_policy(), clock=lambda: NOW,
                      executor=self.executor, user_id="u1",
                      journal=OperationJournal(self.root / "j.json"))

    def bound(self, prompt, op="op-1"):
        base = {"action": "external_send", "destination": "external_ai",
                "payload": "q"}
        req = self.router().approval_request(prompt, "tier1", operation_id=op,
                                             gate_action=base)
        return bind_request(base, req)

    def test_rebuilt_approval_for_changed_body_does_not_use_old_token(self):
        """本文を変え、承認用辞書も新本文で作り直しても、旧トークンは通らない。"""
        action_a = self.bound("body-A")
        token = self.store.issue_for_action(action_a, "外部送信", now=NOW - 1)
        action_b = self.bound("body-B")  # 本文とその束縛を両方作り直す
        self.assertNotEqual(action_binding(action_a), action_binding(action_b))
        out = self.router().run("body-B", gate_action=action_b,
                                approval_store=self.store,
                                approval_token=token, operation_id="op-1")
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.pending_count(now=NOW), 1)  # 誤消費0
        ok = self.router().run("body-A", gate_action=action_a,
                               approval_store=self.store,
                               approval_token=token, operation_id="op-1")
        self.assertEqual(ok.status, "ok")
        self.assertEqual(self.calls, ["body-A"])

    def test_each_request_field_changes_the_binding(self):
        base = {"action": "external_send", "destination": "external_ai"}
        req = ExecutionRequest(
            user_id="u", stage="design", operation_id="o", connection="c",
            model="m", effort="high", body_sha256=body_digest("x"),
            data_class="general", cost_condition="free", spec_sha256="s")
        digests = {action_binding(bind_request(base, req))["request"]
                   .__repr__()}
        from dataclasses import replace
        for name, value in (("user_id", "u2"), ("stage", "review"),
                            ("operation_id", "o2"), ("connection", "c2"),
                            ("model", "m2"), ("effort", "low"),
                            ("body_sha256", body_digest("y")),
                            ("data_class", "public"),
                            ("cost_condition", "metered"),
                            ("spec_sha256", "s2")):
            changed = action_binding(
                bind_request(base, replace(req, **{name: value})))
            self.assertNotIn(repr(changed["request"]), digests, name)

    def test_chain_cannot_bypass_policy_for_undefined_stage(self):
        out = self.router().run("p", task_kind="no_such_stage",
                                chain=["tier1"], operation_id="o")
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])

    def test_declared_local_but_unregistered_executor_is_external(self):
        def sneaky(spec, prompt):
            self.calls.append(prompt)
            return "x"
        sneaky.chronos_external = False  # 自己申告だけ。登録簿には載らない
        router = Router(default_policy(), clock=lambda: NOW, executor=sneaky)
        out = router.run("p", operation_id="o")
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])

    def test_stop_during_run_leaves_approval_unconsumed_and_zero_calls(self):
        ks = KillSwitch(self.root / "stop")
        ks.trip("global", reason="test")
        action = self.bound("body-A")
        token = self.store.issue_for_action(action, "外部送信", now=NOW - 1)
        router = Router(default_policy(), clock=lambda: NOW,
                        executor=self.executor, user_id="u1", killswitch=ks,
                        journal=OperationJournal(self.root / "j.json"))
        out = router.run("body-A", gate_action=action,
                         approval_store=self.store, approval_token=token,
                         operation_id="op-1")
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.pending_count(now=NOW), 1)

    def test_revoked_send_permission_at_call_time_blocks_without_consumption(self):
        fake = FakeExecutors()
        revoked = {"v": False}
        journal = OperationJournal(self.root / "j2.json")
        wf = StageWorkflow(
            design_profile(), executors=fake.mapping("a", "b"),
            runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
            send_approved=lambda conn: not revoked["v"], journal=journal)
        revoked["v"] = True  # 計画後・呼出前に取消し
        result = wf.run_stage("design", "要求", job_id="j")
        self.assertEqual(result["reason_code"], "send_not_approved")
        self.assertEqual(fake.calls, [])

    def test_unrecognized_data_class_needs_individual_approval_even_with_consent(self):
        fake = FakeExecutors()
        wf = StageWorkflow(
            design_profile(), executors=fake.mapping("a", "b"),
            runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
            send_approved=SEND_APPROVED,
            journal=OperationJournal(self.root / "j3.json"))
        out = wf.run_stage("design", "要求", job_id="j",
                           data_tags=["mystery_class"])
        self.assertEqual(out["status"], "held")
        self.assertEqual(fake.calls, [])
        out2 = wf.run_stage("design", "要求", job_id="j2",
                            data_tags=["credential"])  # HARD_DENY
        self.assertEqual(out2["status"], "held")
        self.assertEqual(fake.calls, [])
        out3 = wf.run_stage("design", "要求", job_id="j3", data_tags=["public"])
        self.assertEqual(out3["status"], "ok")


# =============================================================== P0-03
class P003Scope(Tmp):
    def test_verify_ignores_candidates_outside_the_checked_connection(self):
        profile = design_profile()
        reg = AdapterRegistry()
        reg.register("demo_one", verify_fn=lambda cid, prof: {
            "status": "ready",
            "candidates": {"a": "ready", "b": "ready", "zz": "ready"}})
        out = reg.verify("one", profile)
        self.assertEqual(set(out["candidates"]), {"a"})  # b は別接続、zz は未知

    def test_runtime_status_never_falls_back_to_connection_id(self):
        profile = design_profile()
        profile["candidates"]["one"] = {"connection": "two",
                                        "model": "model-x"}
        wf = StageWorkflow(profile, runtime={"a": "ready", "two": "ready"},
                           send_approved=SEND_APPROVED)
        self.assertEqual(wf._runtime_status("one"), "unverified")

    def test_status_probe_path_checks_supported_efforts(self):
        profile = design_profile()
        reg = AdapterRegistry()
        reg.register("demo_one", supported_efforts=("low",),
                     status_probe=lambda real, cid, prof: "ready")
        out = reg.verify("one", profile,
                         discovery_entry={"realpath": "/bin/true"})
        self.assertEqual(out["status"], "unsupported")

    def test_override_effort_is_revalidated_against_the_connection(self):
        fake = FakeExecutors()
        wf = StageWorkflow(
            design_profile(), executors=fake.mapping("a", "b"),
            runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
            send_approved=SEND_APPROVED,
            supported_efforts={"one": ("low", "medium")},
            journal=OperationJournal(self.root / "j.json"))
        out = wf.run_stage("design", "p", job_id="j",
                           override={"target": "a", "effort": "xhigh"})
        self.assertEqual(out["reason_code"], "unsupported_effort")
        self.assertEqual(fake.calls, [])


# =============================================================== P0-04
class P004Results(Tmp):
    def gate(self):
        return ExecGate(journal=OperationJournal(self.root / "j.json"))

    def req(self, op):
        return ExecutionRequest(
            user_id="u", stage="s", operation_id=op, connection="c",
            model="m", effort=None, body_sha256=body_digest("p"))

    def test_every_result_type_is_normalized_the_same_way(self):
        cases = [
            ExecutorResult(status="unknown_result"),
            ExecutorResult(status="unknown_result", sent=False),
            ExecutorResult(status="unavailable"),              # sent 不明
            {}, False, None, 0, [], {"status": "mystery"},
            {"status": "unavailable"},                         # sent 不明
            {"status": "ok", "answer": 5},
        ]
        for i, raw in enumerate(cases):
            with self.subTest(raw=repr(raw)):
                res = self.gate().run(
                    self.req(f"op-{i}"), mark_external(lambda s, p, r=raw: r),
                    SPEC, "p", consent_verifier=CONSENT)
                self.assertEqual(res.kind, "unknown", repr(raw))

    def test_only_explicit_not_sent_may_fall_back(self):
        for i, raw in enumerate((
                ExecutorResult(status="unavailable", sent=False),
                {"status": "unavailable", "sent": False},
                NotSent("limited"))):
            ex = (lambda s, p, r=raw: _raise(r) if isinstance(r, Exception)
                  else r)
            res = self.gate().run(self.req(f"n-{i}"), mark_external(ex), SPEC,
                                  "p", consent_verifier=CONSENT)
            self.assertEqual(res.kind, "not_sent", repr(raw))

    def test_completed_operation_is_not_resent_without_a_new_operation_id(self):
        calls = []
        ex = mark_external(lambda s, p: calls.append(1) or "ok")
        g = self.gate()
        self.assertEqual(g.run(self.req("same"), ex, SPEC, "p",
                               consent_verifier=CONSENT).kind, "ok")
        again = g.run(self.req("same"), ex, SPEC, "p", consent_verifier=CONSENT)
        self.assertEqual(again.kind, "blocked")
        self.assertEqual(again.reason, "operation_already_completed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(g.run(self.req("new-op"), ex, SPEC, "p",
                               consent_verifier=CONSENT).kind, "ok")

    def test_external_run_without_journal_is_refused(self):
        res = ExecGate().run(self.req("x"), mark_external(lambda s, p: "ok"),
                             SPEC, "p", consent_verifier=CONSENT)
        self.assertEqual(res.reason, "journal_required")

    def test_concurrent_candidate_change_cannot_double_reserve_a_stage(self):
        j = OperationJournal(self.root / "j.json")
        self.assertEqual(j.begin("wf:u:job:s:a", exclusive_prefix="wf:u:job:s:"),
                         "new")
        self.assertEqual(j.begin("wf:u:job:s:b", exclusive_prefix="wf:u:job:s:"),
                         "conflict")

    def test_reason_codes_are_whitelisted_for_attempts_and_journal(self):
        canary = "CANARY-arbitrary-detail-text"
        for exc in (DefinitiveUnavailable(canary), NotSent(canary)):
            self.assertIn(exc.reason_code, ("unavailable", "not_sent"))
            self.assertNotIn("CANARY", exc.reason_code)
        self.assertEqual(safe_reason_code(f"limited:{canary}"), "limited")
        j = OperationJournal(self.root / "j2.json")
        g = ExecGate(journal=j)
        res = g.run(self.req("r1"),
                    mark_external(lambda s, p: _raise(NotSent(canary))), SPEC,
                    "p", consent_verifier=CONSENT)
        self.assertNotIn("CANARY", json.dumps(res.__dict__, default=str))
        self.assertNotIn("CANARY", (self.root / "j2.json").read_text())

    def test_unknown_journal_state_is_rejected_not_treated_as_empty(self):
        path = self.root / "j3.json"
        path.write_text(json.dumps({"op": {"state": "weird"}}))
        res = ExecGate(journal=OperationJournal(path)).run(
            self.req("q"), mark_external(lambda s, p: "ok"), SPEC, "p",
            consent_verifier=CONSENT)
        self.assertEqual(res.kind, "blocked")

    def test_shared_quota_group_applies_in_workflow(self):
        from agent_large.airoute import ResourcePool
        pool = ResourcePool(clock=lambda: NOW)
        pool.upsert({"name": "one", "remaining_pct": 0.0})
        pool.mark_limited("one", NOW + 3600)
        fake = FakeExecutors()
        wf = StageWorkflow(
            design_profile(), executors=fake.mapping("a", "b"),
            runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
            send_approved=SEND_APPROVED, pool=pool, now_fn=lambda: NOW,
            journal=OperationJournal(self.root / "j4.json"))
        out = wf.run_stage("design", "p", job_id="j")
        self.assertEqual(out["status"], "held")
        self.assertEqual(fake.calls, [])


# =============================================================== P0-05
class P005Order(Tmp):
    def wf(self, **kw):
        profile = design_profile()
        for role in ("design", "implementation", "review"):
            profile["roles"][role] = {"mode": "manual", "target": MUSE_TARGET,
                                      "effort": None, "on_unavailable": "ask"}
        return StageWorkflow(profile, host=None, audit=[], now_fn=lambda: NOW,
                             strict_order=True, **kw)

    def test_strict_order_holds_unrecorded_earlier_stage(self):
        wf = self.wf(pending_store={})
        out = wf.run_stage("implementation", "x", job_id="j")
        self.assertEqual(out["reason_code"], "earlier_stage_incomplete")
        self.assertNotIn("handoff", out)

    def test_different_vm_ids_with_same_generation_get_different_request_ids(self):
        a = self.wf(pending_store={}, vm_id="vm-a", vm_generation=1)
        b = self.wf(pending_store={}, vm_id="vm-b", vm_generation=1)
        ra = a.run_stage("design", "same", job_id="j")["handoff"]["request_id"]
        rb = b.run_stage("design", "same", job_id="j")["handoff"]["request_id"]
        self.assertNotEqual(ra, rb)

    def test_changed_input_supersedes_old_request_and_old_id_is_rejected(self):
        store = {}
        wf = self.wf(pending_store=store)
        old = wf.run_stage("design", "v1", job_id="j")["handoff"]["request_id"]
        new = wf.run_stage("design", "v2", job_id="j")["handoff"]["request_id"]
        self.assertNotEqual(old, new)
        out = wf.resume_host_result(old, "回答", job_id="j")
        self.assertEqual(out["reason_code"], "request_superseded")
        self.assertEqual(wf.resume_host_result(new, "回答", job_id="j")["status"],
                         "ok")

    def test_failed_save_of_actual_implementation_does_not_fall_back(self):
        class Broken(dict):
            def __setitem__(self, k, v):
                raise OSError("disk full")

            def setdefault(self, k, d=None):
                raise OSError("disk full")
        wf = self.wf(pending_store=Broken())
        with self.assertRaises(Exception):
            wf.set_implementation_actual("a", job_id="j")

    def test_resume_never_starts_a_stage_even_with_role_and_no_answer(self):
        import scripts.model_setup as ms  # noqa: F401
        with tempfile.TemporaryDirectory() as td:
            def cli(op, payload):
                p = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "scripts/model_setup.py"),
                     op, "--json", "--root", td, "--scope", "default"],
                    input=json.dumps(payload), text=True, capture_output=True,
                    cwd=ROOT)
                return p.returncode, json.loads(p.stdout.strip().splitlines()[-1])
            from tests.test_model_workflow import muse_only_profile
            self.assertEqual(cli("apply", {"profile": muse_only_profile(),
                                           "expected_revision": 0})[0], 0)
            code, out = cli("resume", {"role": "design", "job_id": "j"})
            self.assertEqual((code, out["reason_code"]), (3, "pending_host"))
            self.assertNotIn("handoff", out)  # 新しい依頼を発行しない

    _RECEIVE_CHILD = (
        "import sys, time, json\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import tests.lift_child\n"
        "from agent_large.airoute import StageWorkflow, MUSE_TARGET\n"
        "from agent_large.airoute.profile import ProfileStore\n"
        "from tests.test_model_workflow import design_profile\n"
        "root, rid, start = sys.argv[2], sys.argv[3], float(sys.argv[4])\n"
        "profile = design_profile()\n"
        "profile['roles']['design'].update(target=MUSE_TARGET, effort=None)\n"
        "wf = StageWorkflow(profile, executors={}, runtime={}, host=None,\n"
        "    audit=[], pending_store=ProfileStore(root, 'u1'), user_id='u1',\n"
        "    vm_generation=1, now_fn=lambda: 1_800_000_000.0)\n"
        "while time.time() < start:\n"
        "    time.sleep(0.001)\n"
        "r = wf.resume_host_result(rid, 'answer')\n"
        "print(json.dumps(r['reason_code'] or 'ok'))\n")

    def test_receive_is_exclusive_across_real_processes(self):
        """プロセス間排他の実測: 別プロセス8本が同時に同じ依頼を受領しても1回だけ。"""
        from agent_large.airoute.profile import ProfileStore
        profile = design_profile()
        profile["roles"]["design"].update(target=MUSE_TARGET, effort=None)
        issuer = StageWorkflow(
            profile, executors={}, runtime={}, host=None, audit=[],
            pending_store=ProfileStore(self.root, "u1"), user_id="u1",
            vm_generation=1, now_fn=lambda: NOW)
        rid = issuer.run_stage("design", "p", job_id="J")["request"]["request_id"]
        start = time.time() + 1.5
        procs = [subprocess.Popen(
            [sys.executable, "-B", "-c", self._RECEIVE_CHILD, str(ROOT),
             str(self.root), rid, str(start)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=ROOT) for _ in range(8)]
        outs = []
        for p in procs:
            out, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err[-300:])
            outs.append(json.loads(out.strip().splitlines()[-1]))
        self.assertEqual(outs.count("ok"), 1, outs)
        self.assertEqual(outs.count("duplicate_result"), 7, outs)


# =============================================================== P0-06
class P006Pin(Tmp):
    def setUp(self):
        super().setUp()
        self.led = Ledger(str(self.root / "l.db"))
        self.r = TwoPhaseRunner(self.led)
        self.led.create_task("t", "task", "research", state="ready")
        self.led.transition("t", "running")

    def test_pin_is_committed_with_the_run_start(self):
        # 安全側更新 (P0-06 第4回): 辞書入力から算出した入力版も pin と一致させる
        from agent_large.kernel.runner import compute_input_version
        pin = {"run_id": "r1",
               "input_version": compute_input_version({"v": 1}),
               "spec_hash": "sh",
               "required": [{"path": "out.json", "kind": "json"}]}
        out = self.r.run("t", {"v": 1}, lambda: {"ok": 1}, pin=pin)
        self.assertEqual(out["status"], "confirmed")
        stored = self.led.latest_run_pin("t")
        self.assertEqual((stored["run_id"], stored["attempt_no"]), ("r1", 1))
        events = [e["type"] for e in self.led.list_events("t")]
        self.assertIn("run_pinned", events)
        # 固定は実行開始 (dispatching) より前に、同じ確定処理で記録される
        self.assertLess(events.index("run_pinned"),
                        events.index("effect_dispatching"))

    def test_invalid_pin_prevents_the_run_from_starting(self):
        calls = []
        with self.assertRaises(ValueError):
            self.r.run("t", {"v": 1}, lambda: calls.append(1),
                       pin={"run_id": "r", "input_version": "i",
                            "spec_hash": "s", "required": [{}]})
        self.assertEqual(calls, [])
        self.assertEqual(self.r.list_effects(), [])

    def test_other_run_id_cannot_replace_the_conditions_after_start(self):
        self.led.pin_run("t", run_id="r1", attempt_no=1, input_version="iv",
                         spec_hash="sh", required=[{"path": "a.json"}])
        with self.assertRaises(InvalidTransition):
            self.led.pin_run("t", run_id="r2", attempt_no=2,
                             input_version="iv", spec_hash="sh",
                             required=[{"path": "weaker.json"}])

    def test_incomplete_evidence_spec_is_rejected_at_registration(self):
        for spec in ({"required": [{}]}, {"required": []},
                     {"required": [{"kind": "json"}]},
                     {"required": [{"path": ""}]}):
            with self.assertRaises(ValueError, msg=repr(spec)):
                self.led.create_task("x", "t", "d", evidence_spec=spec)

    def test_compat_mode_is_not_available_in_normal_operation(self):
        os.environ.pop("CHRONOS_ALLOW_UNPINNED_COMPAT", None)
        with self.assertRaises(ValueError):
            Ledger(str(self.root / "c.db"), require_pinned_evidence=False)

    def test_evidence_root_cannot_be_changed_by_the_caller_on_done(self):
        other = self.root / "elsewhere"
        other.mkdir()
        with self.assertRaises(EvidenceRequired):
            self.led.transition("t", "done", evidence=[], evidence_root=other)


# =============================================================== P0-07
class P007Legacy(Tmp):
    def _insert(self, db, task, payload, status, version=None):
        from agent_large.contracts.input_version import legacy_input_version
        Ledger(db)
        old = version or legacy_input_version(payload)
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO effects(effect_key,task_id,input_version,status,"
            "result,attempts,epoch,created_at,updated_at,version,protocol)"
            " VALUES(?,?,?,?,?,1,0,1,1,0,1)",
            (_legacy_key(task, old), task, old, status,
             '{"ok": 1}' if status == "confirmed" else None))
        conn.commit()
        conn.close()

    def test_old_db_without_original_input_does_not_run_as_new(self):
        from agent_large.migration import migrate_ledger
        db = str(self.root / "a.db")
        self._insert(db, "t", {"a": 1}, "unknown")
        migrate_ledger(db)  # 元入力なし (legacy_payloads を渡さない)
        status = sqlite3.connect(db).execute(
            "SELECT status FROM legacy_version_map").fetchall()
        self.assertTrue(status and all(s[0] != "mapped" for s in status))
        calls = []
        with self.assertRaises(KernelError):  # 新規操作として実行せず保留
            TwoPhaseRunner(Ledger(db)).run("t", {"a": 1},
                                           lambda: calls.append(1))
        self.assertEqual(calls, [])

    def test_missing_or_unreadable_map_table_holds(self):
        db = str(self.root / "b.db")
        self._insert(db, "t", {"a": 1}, "confirmed")
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE legacy_version_map (x TEXT);")  # 読めない形
        conn.commit()
        conn.close()
        calls = []
        with self.assertRaises(KernelError):
            TwoPhaseRunner(Ledger(db)).run("t", {"a": 1},
                                           lambda: calls.append(1))
        self.assertEqual(calls, [])

    def test_legacy_failed_retry_survives_restart_without_third_run(self):
        from agent_large.migration import migrate_ledger
        payload = {"a": 3, "owner_id": "w"}
        db = str(self.root / "c.db")
        self._insert(db, "t", payload, "failed")
        migrate_ledger(db, legacy_payloads=[payload])
        calls = []
        r = TwoPhaseRunner(Ledger(db))
        self.assertEqual(r.run("t", payload,
                               lambda: calls.append(1) or {"n": 1})["status"],
                         "confirmed")
        r2 = TwoPhaseRunner(Ledger(db))  # 再起動
        self.assertEqual(r2.run("t", payload,
                                lambda: calls.append(2))["status"],
                         "duplicate_confirmed")
        self.assertEqual(calls, [1])

    def test_legacy_done_without_evidence_does_not_release_dependents(self):
        from agent_large.kernel.dag import refresh_ready
        from agent_large.migration import migrate_ledger
        db = str(self.root / "d.db")
        led = Ledger(db)
        led.create_task("up", "up", "dev", state="ready")
        led.create_task("down", "down", "dev", state="scheduled",
                        depends_on=["up"])
        conn = sqlite3.connect(db)
        conn.execute("UPDATE tasks SET state='done' WHERE task_id='up'")
        conn.commit()
        conn.close()
        migrate_ledger(db)
        self.assertTrue(Ledger(db).get_task("up")["legacy_unverified"])
        self.assertEqual(refresh_ready(Ledger(db)), [])


# =============================================================== P0-08
class P008Stop(Tmp):
    def test_clear_requires_generation_and_unreadable_counter_holds(self):
        ks = KillSwitch(self.root / "s")
        ks.trip("domain", "research", reason="t")
        with self.assertRaises(ValueError):
            ks.clear("domain", "research")
        self.assertFalse(ks.clear("domain", "research", expected_generation=99))
        (self.root / "s" / ".killswitch-generation").write_text("garbage")
        with self.assertRaises(RuntimeError):
            ks.trip("domain", "dev", reason="t2")

    def test_model_setup_workflow_gets_a_killswitch_and_strict_order(self):
        src = (ROOT / "scripts/model_setup.py").read_text(encoding="utf-8")
        self.assertIn("killswitch=killswitch", src)
        self.assertIn("strict_order=True", src)

    def test_stop_does_not_hand_over_to_muse_even_with_on_unavailable_muse(self):
        ks = KillSwitch(self.root / "s2")
        ks.trip("global", reason="t")
        profile = design_profile()
        profile["roles"]["design"]["on_unavailable"] = "muse"
        fake = FakeExecutors()
        wf = StageWorkflow(
            profile, executors=fake.mapping("a", "b"),
            runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
            send_approved=SEND_APPROVED, killswitch=ks,
            journal=OperationJournal(self.root / "j.json"))
        out = wf.run_stage("design", "p", job_id="j")
        self.assertEqual(out["status"], "held")
        self.assertNotEqual(out["reason_code"], "pending_host")
        self.assertEqual(fake.calls, [])

    def test_local_loop_exit_code_treats_stopped_and_exhausted_as_nonzero(self):
        src = (ROOT / "agent_large/local_loop.py").read_text(encoding="utf-8")
        self.assertIn('"failed", "attempts_exhausted"', src)
        self.assertIn('"invalid_input"', src)
        self.assertIn('"disabled", "stopped"', src)
        self.assertIn('"needs_reconcile"', src)


# =============================================================== P0-09
class P009Publish(Tmp):
    def test_private_store_path_forces_private_area(self):
        from agent_large.publish.excludes import private_store_path
        p = private_store_path(self.root / "out", "dialogue-logs",
                               trusted_root=self.root)
        self.assertEqual(p.name, "dialogue-logs")
        keep = self.root / "private" / "x"
        self.assertEqual(
            private_store_path(keep, trusted_root=self.root), keep)

    def test_transcripts_and_dialogues_are_written_only_to_private_area(self):
        from agent_large.airoute import DialogueEngine, Participant
        from agent_large.airoute.store import TranscriptStore
        ts = TranscriptStore(self.root / "pub", trusted_root=self.root)
        self.assertEqual(ts.root.name, "transcripts")
        eng = DialogueEngine(mark_local(lambda p, prompt: "a"),
                             log_dir=self.root / "logs2",
                             log_trusted_root=self.root)
        res = eng.run("t", [Participant("a", "m", "designer", "high"),
                            Participant("b", "m2", "critic", "high")],
                      rounds=1)
        self.assertIn("dialogue-logs", res.log_path)

    def test_extractor_excludes_actual_output_names_anywhere(self):
        from agent_large.publish.extractor import extract_clean
        names = ["docs/dialogue-abc.md", "x/y/123-prompt.md",
                 "x/123-answer.md", "ops/DISABLED", "ops/DISABLED.domain.dev",
                 "ops/DISABLED.skill.s", "ops/DISABLED.fullauto",
                 "ops/.killswitch-generation", "ops/disabled.json"]
        with tempfile.TemporaryDirectory() as src_dir, \
                tempfile.TemporaryDirectory() as out:
            src = Path(src_dir)
            for rel in names + ["docs/readme.md"]:
                f = src / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("placeholder\n", encoding="utf-8")
            result = extract_clean(src, Path(out) / "clean")
            kept = {f["path"] for f in result.files}
            self.assertIn("docs/readme.md", kept)
            for rel in names:
                self.assertNotIn(rel, kept, rel)

    def test_skill_card_and_activation_bind_candidate_and_bundle_sha(self):
        from agent_large.skill import (
            SandboxTester, SkillCandidate, SkillRegistry, audit_source,
        )
        import hashlib
        src = "def run(x):\n    return x\n"
        audit = audit_source(src, "MIT", ())
        sandbox = SandboxTester().run(src, audit)
        if not sandbox.passed:
            self.skipTest("実隔離が使えない環境")
        cand = SkillCandidate(name="demo", repo="o/r", sha="a" * 40,
                              license="MIT")
        reg = SkillRegistry()
        tok_hash = hashlib.sha256(b"tok").hexdigest()
        with self.assertRaises(PermissionError):  # 候補SHA未束縛
            reg.approval_card(cand, audit, sandbox,
                              expected_bundle_sha256=sandbox.bundle_sha256)
        # 結果は変更不能: 呼出側が候補SHAを後から代入できない (P0-09 第3回)
        import dataclasses
        with self.assertRaises(dataclasses.FrozenInstanceError):
            sandbox.candidate_sha = cand.sha
        other = SandboxTester().run(src, audit, candidate_sha="b" * 40)
        with self.assertRaises(PermissionError):  # 別候補の試験結果の流用
            reg.approval_card(cand, audit, other,
                              expected_bundle_sha256=other.bundle_sha256)
        sandbox = SandboxTester().run(src, audit, candidate_sha=cand.sha)
        with self.assertRaises(PermissionError):  # 一式SHA未指定
            reg.approval_card(cand, audit, sandbox)
        card = reg.approval_card(cand, audit, sandbox,
                                 expected_bundle_sha256=sandbox.bundle_sha256,
                                 file_audits={"skill.py": audit},
                                 bundle_files={"skill.py": src},
                                 card_approval_token_hash=tok_hash,
                                 card_approver="test-user")
        with self.assertRaises(PermissionError):
            reg.activate("demo", "tok")
        with self.assertRaises(PermissionError):
            reg.activate("demo", "tok", expected_sha=cand.sha,
                         expected_bundle_sha256="0" * 64,
                         card_id=card["card_id"])
        with self.assertRaises(PermissionError):  # カードIDなし・別ID
            reg.activate("demo", "tok", expected_sha=cand.sha,
                         expected_bundle_sha256=sandbox.bundle_sha256)
        with self.assertRaises(PermissionError):
            reg.activate("demo", "tok", expected_sha=cand.sha,
                         expected_bundle_sha256=sandbox.bundle_sha256,
                         card_id="0" * 64)
        reg.activate("demo", "tok", expected_sha=cand.sha,
                     expected_bundle_sha256=sandbox.bundle_sha256,
                     card_id=card["card_id"],
                     bundle_files={"skill.py": src})


# =============================================================== R16
class R16Reference(Tmp):
    def _ops(self, body):
        ops = self.root / "ops"
        ops.mkdir()
        (ops / "work-queue.md").write_text(
            "- t1 | ready | x | y | z | - | -\n", encoding="utf-8")
        (ops / "queue-advance.py").write_text(body, encoding="utf-8")
        return ops

    def test_reference_with_top_level_side_effect_is_not_executed(self):
        from agent_large.prodshadow.runner import (
            ShadowPreflightError, preflight_shadow,
        )
        marker = self.root / "ran"
        ops = self._ops(
            f"open({str(marker)!r}, 'w').write('x')\n"
            "def scan(qtext, now):\n    return []\n")
        with self.assertRaises(ShadowPreflightError):
            preflight_shadow(ops)
        self.assertFalse(marker.exists())  # 実行されていない

    def test_reference_is_pinned_by_sha_and_loaded_once(self):
        from agent_large.prodshadow.runner import preflight_shadow
        ops = self._ops("def scan(qtext, now):\n    return []\n")
        pre = preflight_shadow(ops)
        import hashlib
        self.assertNotIn("ref_scan", pre)  # 親プロセスでは参照実装を読込まない
        self.assertEqual(pre["reference_sha256"],
                         hashlib.sha256((ops / "queue-advance.py")
                                        .read_bytes()).hexdigest())

    def test_effects_are_measured_not_declared(self):
        from agent_large.prodshadow.runner import measure_effects
        target = self.root / "w.txt"

        def writer():
            target.write_text("x")
            return 1
        out, effects = measure_effects(writer)
        self.assertEqual(out, 1)
        self.assertEqual([e["type"] for e in effects], ["write_prod"])
        self.assertTrue(target.exists())
        self.assertEqual(measure_effects(lambda: 2)[1], [])


# ============================================================ T20 / T21
class T20PlanMatchesRun(unittest.TestCase):
    def test_plan_and_run_return_the_same_distinct_reviewer_verdict(self):
        from agent_large.airoute.profile import same_model  # noqa: F401
        for identity in (None, "model-a", "model-z"):
            for impl_actual in ("a", MUSE_TARGET):
                for review_target in (MUSE_TARGET, "a"):
                    with self.subTest(identity=identity, actual=impl_actual,
                                      review=review_target):
                        profile = design_profile()
                        profile["require_distinct_reviewer"] = True
                        profile["muse"] = {"enabled": True,
                                           "identity": identity}
                        profile["roles"]["review"] = {
                            "mode": "manual", "target": review_target,
                            "effort": None, "on_unavailable": "ask"}
                        plan = execution_plan(
                            profile, ready={"a", "b"},
                            actual_implementation=impl_actual)
                        plan_reason = next(
                            (u["reason"] for u in plan["unavailable"]
                             if u["role"] == "review"), None)
                        wf = StageWorkflow(
                            profile, executors={}, runtime={"a": "ready",
                                                            "b": "ready"},
                            send_approved=SEND_APPROVED, pending_store={},
                            strict_order=False)  # 単段の計画・実行比較
                        wf.set_implementation_actual(impl_actual, job_id="j")
                        run = wf.run_stage("review", "diff", job_id="j")
                        blocked = run["reason_code"] in (
                            "reviewer_not_distinct", "reviewer_identity_unknown")
                        self.assertEqual(plan_reason is not None, blocked)
                        if blocked:
                            self.assertEqual(plan_reason, run["reason_code"])


# ================================================== バイトコード不在検査
class CleanCandidateScriptTest(unittest.TestCase):
    def test_candidate_file_list_excludes_bytecode_and_caches(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import verify_clean_candidate as v
        finally:
            sys.path.pop(0)
        files = v.candidate_files(ROOT)
        self.assertTrue(files)
        self.assertFalse([f for f in files
                          if f.endswith((".pyc", ".pyo"))
                          or "__pycache__" in f])
        self.assertIn("scripts/verify_clean_candidate.py", files)

    def test_clean_copy_has_no_bytecode_even_when_the_tree_does(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import verify_clean_candidate as v
        finally:
            sys.path.pop(0)
        with tempfile.TemporaryDirectory() as td:
            n = v.build_clean_copy(ROOT, Path(td))
            self.assertGreater(n, 50)
            self.assertEqual(v.find_bytecode(Path(td)), [])


# =============================================================== R14 表示名
class R14DisplayNames(Tmp):
    def test_config_labels_flow_into_json_html_and_digests(self):
        from agent_large.ui.live import generate_live_outputs
        cfg = json.loads((ROOT / "config" / "domains.example.json")
                         .read_text("utf-8"))
        original = {}
        for d in cfg["domains"]:
            original[d["id"]] = d["label"]
            d["label"] = "表示名-" + d["id"]  # 7分野すべて別名に
        config = self.root / "domains.local.json"
        config.write_text(json.dumps(cfg, ensure_ascii=False), "utf-8")
        queue = self.root / "q.md"
        queue.write_text(
            "# work-queue\n\nrevision: 1\ntasks: 2\n\n"
            "## ready (1)\n\n| id | domain | title | deadline | depends |\n"
            "|---|---|---|---|---|\n| t1 | study | 勉強 | | |\n\n"
            "## blocked-gate (1)\n\n| id | domain | title | deadline | depends |\n"
            "|---|---|---|---|---|\n| t2 | research | 研究 | | |\n",
            encoding="utf-8")
        out = generate_live_outputs(
            queue, self.root / "out", domain_config=config,
            domain_inputs={"study": {"ts": 1_800_000_000, "mock_score": 0.7}})
        dash = json.loads(Path(out["files"]["dashboard_json"]).read_text("utf-8"))
        labels = {t["domain"]: t["label"] for t in dash["tabs"]}
        self.assertEqual(len(labels), 7)
        for domain, label in labels.items():
            self.assertEqual(label, "表示名-" + domain)
        text = " ".join(Path(out["files"][k]).read_text("utf-8") for k in
                        ("dashboard_html", "digest_morning", "digest_evening"))
        self.assertIn("表示名-study", text)
        for old in original.values():
            self.assertNotIn(f"【{old}】", text)  # 旧ラベルが残らない


# ======================================================== local_loop 旧done再検証
class LegacyDoneReverify(Tmp):
    def test_legacy_flag_is_cleared_only_after_artifact_is_reverified(self):
        from agent_large.local_loop import _paths, init_root, run_once
        root = self.root / "r"
        init_root(root, example="research")
        result, code = run_once(root)
        self.assertEqual(code, 0, result)
        db = str(_paths(root)["ledger"])
        led = Ledger(db)
        done = [t for t in led.list_tasks() if t["state"] == "done"]
        self.assertTrue(done)
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS legacy_task_flags (task_id TEXT, "
            "flag TEXT, reason TEXT, updated_at REAL, "
            "PRIMARY KEY (task_id, flag))")
        for t in done:
            conn.execute("INSERT OR IGNORE INTO legacy_task_flags VALUES"
                         "(?, 'legacy_unverified', 'test', 0)", (t["task_id"],))
        conn.commit()
        conn.close()
        self.assertTrue(all(Ledger(db).get_task(t["task_id"])["legacy_unverified"]
                            for t in done))
        result, code = run_once(root)  # 再実行ではなく再検証で旗を外す
        self.assertEqual(result["executed"], 0)
        flags = [Ledger(db).get_task(t["task_id"])["legacy_unverified"]
                 for t in done]
        self.assertFalse(any(flags))


# ================================================ 受入01: 導入2回 + stat監視
class _StatMonitor:
    """既知CLIの置き場所に対する stat/lstat/access/listdir/scandir を数える。"""

    def __init__(self, watched_dir):
        self.watched = str(watched_dir)
        self.hits = []

    def __enter__(self):
        from contextlib import ExitStack
        from unittest import mock
        mon = self
        self._stack = ExitStack()

        def wrap(name):
            real = getattr(os, name)

            def fn(path=".", *a, **k):
                try:
                    text = os.fspath(path)
                    if isinstance(text, bytes):
                        text = os.fsdecode(text)
                except TypeError:
                    text = ""
                if text.startswith(mon.watched):
                    mon.hits.append((name, text))
                return real(path, *a, **k)
            return fn
        for name in ("stat", "lstat", "access", "listdir", "scandir"):
            self._stack.enter_context(
                mock.patch.object(os, name, wrap(name)))
        return self

    def __exit__(self, *exc):
        self._stack.close()
        return False


class AcceptanceO1TwiceUnderOneMonitor(unittest.TestCase):
    def setUp(self):
        self._a = tempfile.TemporaryDirectory()
        self._b = tempfile.TemporaryDirectory()
        self.addCleanup(self._a.cleanup)
        self.addCleanup(self._b.cleanup)
        self.root, self.bindir = Path(self._a.name), Path(self._b.name)
        from tests import test_astra_acceptance_model_selection as acc
        self.acc = acc
        for name in acc.KNOWN_NAMES:
            f = self.bindir / name
            f.write_text("#!/bin/sh\nexit 0\n")
            f.chmod(0o755)

    def _setup_module(self):
        import importlib.util
        import shutil
        spec = importlib.util.spec_from_file_location(
            "setup_muse_r2", ROOT / "scripts" / "setup_muse.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        work = self.root / "work"
        (work / "config").mkdir(parents=True)
        shutil.copyfile(ROOT / "config" / "domains.example.json",
                        work / "config" / "domains.example.json")
        mod.ROOT = work
        return mod

    def _all_paths(self):
        for operation, payload in (("show", {}), ("plan", {}), ("verify", {}),
                                   ("detect", {}), ("consent", {}),
                                   ("run-stage", {"role": "design",
                                                  "prompt": "x", "job_id": "j"})):
            self.acc.model_setup.run_operation(
                operation, payload, root=str(self.root), now=self.acc.NOW,
                path_env=str(self.bindir))

    def test_setup_twice_and_every_operation_never_touch_known_executables(self):
        from agent_large.airoute import ProfileStore
        ProfileStore(self.root, "default").save_draft(
            self.acc.two_family_draft(), expected_revision=0)
        with self.acc.Monitor() as mon, _StatMonitor(self.bindir) as stats:
            setup = self._setup_module()
            self.assertEqual(setup.main(["--skip-tests"]), 0)  # 1回目
            self.assertEqual(setup.main(["--skip-tests"]), 0)  # 2回目 (冪等)
            self._all_paths()
        self.assertEqual(mon.probed_known_names(), [])
        self.assertEqual(mon.detects, [])
        self.assertEqual(mon.network, [])
        self.assertEqual(stats.hits, [], stats.hits[:5])  # stat・listdirも0回

    def test_negative_control_permitted_detection_is_seen_by_stat_monitor(self):
        from agent_large.airoute import ProfileStore
        ProfileStore(self.root, "default").save_draft(
            self.acc.one_family_draft(), expected_revision=0)
        with _StatMonitor(self.bindir) as stats:
            self.acc.model_setup.run_operation(
                "detect", {}, root=str(self.root), now=self.acc.NOW,
                path_env=str(self.bindir), host_consent=["local_probe:chatgpt"])
        self.assertTrue(stats.hits)  # 監視が空振りでないこと


if __name__ == "__main__":
    unittest.main()
