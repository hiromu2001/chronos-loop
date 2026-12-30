"""Astra必須修正 P0-02 / P0-03 / P0-04 / P0-05 の追加試験。

実外部AI・課金・外部送信は一切しない (全て偽の実行器・一時ディレクトリ)。
"""
import copy
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from agent_large.airoute import (
    MUSE_TARGET, AdapterRegistry, DialogueEngine, DialogueHeld, ExecutorResult,
    Participant, ResourcePool, Router, default_policy,
)
from tests.consent_helper import StageWorkflow
from agent_large.airoute import consent as consent_mod
from agent_large.airoute.adapters import NotSent
from agent_large.airoute.execgate import (
    ExecGate, ExecutionRequest, bind_action, bind_request, body_digest,
    mark_external, mark_local,
)
from agent_large.airoute.journal import OperationJournal
from agent_large.airoute.profile import ProfileStore
from agent_large.airoute.router import ExecutorError
from agent_large.safety.killswitch import KillSwitch
from agent_large.safety.tokens import ApprovalTokenStore
from tests.test_model_workflow import FakeExecutors, design_profile

NOW = 1_800_000_000.0
ROOT = str(Path(__file__).resolve().parents[1])


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)


# ---------------------------------------------------------------- P0-02
class ApprovalBindingTest(TmpCase):
    def setUp(self):
        super().setUp()
        self.store = ApprovalTokenStore(self.root / "tokens")
        self.calls = []

        def executor(spec, prompt):
            self.calls.append((spec.key, prompt))
            return "answer"
        self.executor = executor

    def router(self, **kw):
        kw.setdefault("journal", OperationJournal(self.root / "router-j.json"))
        return Router(default_policy(), clock=lambda: NOW, **kw)

    def action(self, prompt="body-A", model="tier1", operation_id="op-1"):
        base = {"action": "external_send", "destination": "external_ai",
                "payload": "q"}
        router = self.router()
        req = router.approval_request(prompt, model, operation_id=operation_id,
                                      gate_action=base)
        return bind_request(base, req)

    def run_router(self, prompt, action, token, executor=None,
                   operation_id="op-1", **kw):
        router = self.router(executor=executor or mark_external(self.executor))
        return router.run(prompt, gate_action=action, approval_store=self.store,
                          approval_token=token, operation_id=operation_id, **kw)

    def test_destination_swap_holds_without_call_or_consumption(self):
        action = self.action()
        token = self.store.issue_for_action(action, "外部送信", now=NOW - 1)
        swapped = dict(action, destination="other_ai")
        out = self.run_router("body-A", swapped, token)
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.pending_count(now=NOW), 1)

    def test_body_swap_holds_without_call_or_consumption(self):
        action = self.action(prompt="body-A")
        token = self.store.issue_for_action(action, "外部送信", now=NOW - 1)
        out = self.run_router("body-B (差し替え)", action, token)
        self.assertEqual(out.status, "held")
        self.assertIn("approval_body_mismatch", out.hold_reason)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.pending_count(now=NOW), 1)
        ok = self.run_router("body-A", action, token)  # 正しい本文なら通る
        self.assertEqual(ok.status, "ok")
        self.assertEqual(len(self.calls), 1)

    def test_approved_model_cannot_be_swapped_for_other_model(self):
        action = self.action(model="tier2")
        token = self.store.issue_for_action(action, "外部送信", now=NOW - 1)
        out = self.run_router("body-A", action, token)
        # 承認は tier2 に束縛。tier1 など別モデルへは流れない。
        self.assertEqual([c[0] for c in self.calls], ["tier2"])
        self.assertEqual(out.used_model, "tier2")
        self.calls.clear()
        action2 = {"action": "external_send", "destination": "external_ai",
                   "payload": "q", "model": "not-in-chain"}
        token2 = self.store.issue_for_action(action2, "外部送信", now=NOW - 1)
        out2 = self.run_router("body-A", action2, token2)
        self.assertEqual(out2.status, "held")
        self.assertEqual(self.calls, [])

    def test_missing_binding_fields_hold(self):
        plain = {"action": "external_send", "destination": "external_ai",
                 "payload": "q"}
        token = self.store.issue_for_action(plain, "外部送信", now=NOW - 1)
        out = self.run_router("body-A", plain, token)
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])

    def test_expired_and_used_approval_hold(self):
        action = self.action()
        token = self.store.issue_for_action(action, "外部送信", ttl_seconds=10,
                                            now=NOW - 100)
        out = self.run_router("body-A", action, token)
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])
        token = self.store.issue_for_action(action, "外部送信", now=NOW - 1)
        self.assertTrue(self.store.consume(
            token, __import__("agent_large.safety.tokens",
                              fromlist=["action_binding"]).action_binding(action),
            category="外部送信", now=NOW)[0])  # 取消し・使用済みの代わり
        out = self.run_router("body-A", action, token)
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])

    def test_required_model_runs_first_and_alone(self):
        # 必須モデルより先に並んだ別モデルが成功して終わる、を許さない
        policy = {
            "judge_chain_order": ["tier2", "tier1"],
            "models": {"tier1": {"cli": "x", "model": "m1"},
                       "tier2": {"cli": "y", "model": "m2"}},
            "task_routes": {"review": {"chain": ["tier2", "tier1"],
                                       "required": "tier1"}},
        }
        router = Router(policy, executor=mark_local(self.executor),
                        clock=lambda: NOW)
        out = router.run("x", task_kind="review")
        self.assertEqual([c[0] for c in self.calls], ["tier1"])
        self.assertEqual(out.used_model, "tier1")

    def test_locked_zero_cost_required_model_not_called(self):
        pool = ResourcePool([{"name": "tier1", "remaining_pct": 90,
                              "locked": True}], clock=lambda: NOW)
        router = Router(default_policy(), pool=pool,
                        executor=mark_local(self.executor), clock=lambda: NOW)
        out = router.run("x", task_kind="crossing_pre_review", crossing=True,
                         cost_pct=0.0)
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])

    def test_undeclared_executor_is_external_and_needs_gate(self):
        out = self.router(executor=self.executor).run("x")
        self.assertEqual(out.status, "held")
        self.assertIn("gate_required", out.hold_reason)
        self.assertEqual(self.calls, [])

    def test_undefined_task_kind_is_not_routed_to_default_chain(self):
        router = self.router(executor=mark_local(self.executor))
        out = router.run("x", task_kind="brand_new_unlisted_stage")
        self.assertEqual(out.status, "held")
        self.assertIn("task_kind_undefined", out.hold_reason)
        self.assertEqual(self.calls, [])

    def test_stop_blocks_before_call(self):
        ks = KillSwitch(self.root / "stop")
        ks.trip("fullauto", reason="x")
        router = self.router(executor=mark_local(self.executor), killswitch=ks)
        out = router.run("x")
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])
        (self.root / "stop" / "DISABLED.fullauto").write_text("null")  # 不明形式
        out = router.run("x")
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])

    def test_direct_adapter_and_dialogue_apis_are_gated(self):
        registry = AdapterRegistry()
        registry.register("demo", self.executor)  # 宣言なし = 外部扱い
        res = registry.execute("demo", {"candidate_id": "a"}, "x")
        self.assertEqual(res.status, "held")
        self.assertEqual(res.reason_code, "gate_required")
        self.assertEqual(self.calls, [])
        engine = DialogueEngine(self.executor)
        parts = [Participant("a", model_key="m", role="designer"),
                 Participant("b", model_key="n", role="critic")]
        with self.assertRaises(DialogueHeld):
            engine.run("t", parts, rounds=1)
        self.assertEqual(self.calls, [])

    def test_gate_rejects_request_body_mismatch_and_incomplete(self):
        gate = ExecGate()
        calls = []
        req = ExecutionRequest("u", "s", "op1", "c", "m", None,
                               body_digest("other"))
        res = gate.run(req, mark_local(lambda s, p: calls.append(1)), {}, "body")
        self.assertEqual(res.kind, "blocked")
        self.assertEqual(calls, [])
        req = ExecutionRequest("u", "", "op1", "c", "m", None, body_digest("b"))
        self.assertEqual(
            gate.run(req, mark_local(lambda s, p: calls.append(1)), {}, "b").kind,
            "blocked")
        self.assertEqual(calls, [])


# ---------------------------------------------------------------- P0-04
def staged_workflow(profile, fake, *, store=None, journal=None, runtime=None,
                    send=None, **kw):
    if journal is None:
        journal = OperationJournal(
            Path(tempfile.mkdtemp(prefix="wf-p0-")) / "journal.json")
    return StageWorkflow(
        profile, executors=fake.mapping("a", "b"),
        runtime={"a": "ready", "b": "ready"} if runtime is None else runtime,
        host=None, audit=[], send_approved={"one", "two"} if send is None
        else send, pending_store=store, journal=journal, user_id="u1",
        vm_generation=1, **kw)


CRASH_CHILD = r'''
import os, sys
sys.path.insert(0, sys.argv[1])
import tests.lift_child  # 子プロセスの保留解除 (試験専用)
from tests.consent_helper import StageWorkflow
from agent_large.airoute.journal import OperationJournal
from tests.test_model_workflow import design_profile
def crashing(spec, prompt):
    open(sys.argv[3], "a").write("sent\n")   # 外部へ送った
    os._exit(9)                              # 返事を受ける前に強制終了
wf = StageWorkflow(design_profile(), executors=dict(a=crashing, b=crashing),
                   runtime=dict(a="ready", b="ready"), host=None, audit=[],
                   send_approved={"one", "two"}, user_id="u1", vm_generation=1,
                   journal=OperationJournal(sys.argv[2]))
wf.run_stage("design", "p", job_id="J1")
'''


class UnknownResultPersistenceTest(TmpCase):
    def test_crash_after_send_then_other_process_resumes_without_resend(self):
        journal_path = self.root / "journal.json"
        marker = self.root / "sent.txt"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", CRASH_CHILD, ROOT, str(journal_path),
             str(marker)], capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 9, proc.stderr.decode()[-300:])
        self.assertEqual(marker.read_text().count("sent"), 1)
        fake = FakeExecutors()
        wf = staged_workflow(design_profile(), fake,
                             journal=OperationJournal(journal_path))
        out = wf.run_stage("design", "p", job_id="J1")  # 別プロセスで同一ジョブ再開
        self.assertEqual(out["status"], "held")
        self.assertEqual(out["reason_code"], "unknown_result")
        self.assertEqual(fake.calls, [])  # 再送・代替0回
        # 別のジョブは影響を受けない
        other = wf.run_stage("design", "p", job_id="J2")
        self.assertEqual(other["status"], "ok")

    def test_dict_unknown_result_without_flags_is_unknown_and_not_fallback(self):
        profile = design_profile()
        profile["roles"]["design"].update(
            on_unavailable="fallback", alternatives=["b"])
        calls = []

        def a_exec(spec, prompt):
            calls.append("a")
            return {"status": "unknown_result"}  # sent/unknown の補助フラグなし

        def b_exec(spec, prompt):
            calls.append("b")
            return "b-answer"
        wf = StageWorkflow(profile, executors={"a": a_exec, "b": b_exec},
                           runtime={"a": "ready", "b": "ready"}, host=None,
                           audit=[], send_approved={"one", "two"},
                           journal=OperationJournal(self.root / "j-unk.json"))
        out = wf.run_stage("design", "p", job_id="J")
        self.assertEqual(out["reason_code"], "unknown_result")
        self.assertEqual(calls, ["a"])
        for idx, raw in enumerate(({"status": "failed"}, {"status": "weird"},
                                   {"status": "unavailable"})):  # sent 未指定は未送信と確認不能
            calls.clear()
            wf = StageWorkflow(
                profile, executors={"a": lambda s, p, raw=raw: raw,
                                    "b": b_exec},
                runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
                send_approved={"one", "two"},
                journal=OperationJournal(self.root / f"j-unk-{idx}.json"))
            out = wf.run_stage("design", "p", job_id="K")
            self.assertEqual(out["reason_code"], "unknown_result", raw)
            self.assertEqual(calls, [], raw)

    def test_explicit_not_sent_unavailable_may_fall_back(self):
        profile = design_profile()
        profile["roles"]["design"].update(
            on_unavailable="fallback", alternatives=["b"])
        calls = []
        wf = StageWorkflow(
            profile,
            executors={"a": lambda s, p: {"status": "unavailable",
                                          "sent": False,
                                          "reason_code": "limited"},
                       "b": lambda s, p: calls.append("b") or "ok"},
            runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
            send_approved={"one", "two"},
            journal=OperationJournal(self.root / "j-fb.json"))
        out = wf.run_stage("design", "p", job_id="J")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["actual_target"], "b")

    def test_auth_expired_and_denied_alternative_do_not_continue(self):
        profile = design_profile()
        profile["roles"]["design"].update(
            on_unavailable="fallback", alternatives=["b"])
        fake = FakeExecutors()
        wf = staged_workflow(profile, fake,
                             runtime={"a": "needs_auth", "b": "ready"})
        out = wf.run_stage("design", "p", job_id="J")
        self.assertEqual(out["status"], "held")
        self.assertEqual(out["reason_code"], "needs_auth")
        self.assertEqual(fake.calls, [])
        # 代替先が承認拒否 (send 許可なし) になったら、さらに次の候補へ進まない
        profile["roles"]["design"]["alternatives"] = ["b", "a"]
        fake = FakeExecutors()
        wf = staged_workflow(profile, fake,
                             runtime={"a": "unverified", "b": "ready"},
                             send={"one"})
        out = wf.run_stage("design", "p", job_id="J2")
        self.assertEqual(out["status"], "held")
        self.assertEqual(out["reason_code"], "send_not_approved")
        self.assertEqual(fake.calls, [])

    def test_router_generic_exception_unknown_persisted_across_restart(self):
        journal = OperationJournal(self.root / "j.json")
        calls = []

        def boom(spec, prompt):
            calls.append(spec.key)
            raise RuntimeError("secret-xyz")
        router = Router(default_policy(), executor=mark_local(boom),
                        journal=journal, clock=lambda: NOW)
        out = router.run("x", operation_id="job-1")
        self.assertEqual(out.status, "held")
        self.assertEqual(calls, ["tier1"])
        # 再起動相当: 新しいルーター・新しいジャーナルで同一操作を再実行しても再送しない
        router2 = Router(default_policy(), executor=mark_local(boom),
                         journal=OperationJournal(self.root / "j.json"),
                         clock=lambda: NOW)
        out = router2.run("x", operation_id="job-1")
        self.assertEqual(out.status, "held")
        self.assertEqual(calls, ["tier1"])
        self.assertNotIn("secret-xyz",
                         (self.root / "j.json").read_text(encoding="utf-8"))

    def test_shared_quota_group_is_summed_across_efforts_and_names(self):
        policy = {
            "judge_chain_order": ["m_low", "m_high"],
            "models": {
                "m_low": {"cli": "c", "model": "m", "effort": "low",
                          "quota_group": "contract"},
                "m_high": {"cli": "c", "model": "m", "effort": "high",
                           "quota_group": "contract"}},
        }
        pool = ResourcePool([{"name": "contract", "remaining_pct": 10,
                              "floor_pct": 5}], clock=lambda: NOW)
        calls = []
        router = Router(policy, pool=pool, clock=lambda: NOW,
                        executor=mark_local(lambda s, p: calls.append(s.key)
                                            or "ok"),
                        )
        first = router.run("x", chain=["m_low"], cost_pct=4)
        self.assertEqual(first.status, "ok")
        # 別の思考量・別名のモデルでも、同じ契約枠の残りを使う
        second = router.run("x", chain=["m_high"], cost_pct=4)
        self.assertNotEqual(second.status, "ok")  # 残り6-4=2 < floor 5 を守る
        self.assertEqual(calls, ["m_low"])

    def test_effort_none_is_omitted_not_medium(self):
        profile = design_profile()
        profile["roles"]["design"]["effort"] = None
        fake = FakeExecutors()
        wf = staged_workflow(profile, fake)
        wf.run_stage("design", "p", job_id="J")
        self.assertNotIn("effort", fake.calls[0][0])

    def test_not_sent_error_class_and_plain_executor_error(self):
        out_calls = []

        def plain(spec, prompt):
            out_calls.append(spec.key)
            raise ExecutorError("detail with token abc")
        r = Router(default_policy(), executor=mark_local(plain),
                   clock=lambda: NOW).run("x")
        self.assertEqual(r.status, "held")  # 汎用の実行器エラーは結果不明
        self.assertEqual(out_calls, ["tier1"])

        def definitive(spec, prompt):
            out_calls.append(spec.key)
            if spec.key == "tier1":
                raise NotSent("preflight_failed")
            return "ok"
        out_calls.clear()
        r = Router(default_policy(), executor=mark_local(definitive),
                   clock=lambda: NOW).run("x")
        self.assertEqual(r.used_model, "tier2")


# ---------------------------------------------------------------- P0-03
class ConsentTest(TmpCase):
    def setUp(self):
        super().setUp()
        self.store = ProfileStore(self.root, "u1")
        self.profile = {
            "revision": 1,
            "connections": {"c1": {"adapter": "x", "billing": "subscription_only"},
                            "c2": {"adapter": "y", "billing": "subscription_only"}},
            "candidates": {}, "roles": {}}

    def test_candidate_id_colliding_with_other_connection_is_not_approved(self):
        profile = design_profile()
        # 候補ID "two" は接続 "one" に属する。接続 "two" の許可を流用できない。
        profile["candidates"] = {
            "a": {"connection": "one", "model": "model-a"},
            "two": {"connection": "one", "model": "model-c"}}
        profile["roles"]["design"]["target"] = "two"
        fake = FakeExecutors()
        wf = StageWorkflow(
            profile, executors={"two": fake.executor("two")},
            runtime={"two": "ready"}, host=None, audit=[],
            send_approved={"two"})  # 許可されているのは接続 "two" だけ
        out = wf.run_stage("design", "p", job_id="J")
        self.assertEqual(out["status"], "held")
        self.assertEqual(out["reason_code"], "send_not_approved")
        self.assertEqual(fake.calls, [])
        # 呼出側の判定関数は外部実行の承認にならない (P0-02)。真を返しても保留
        wf = StageWorkflow(
            profile, executors={"two": fake.executor("two")},
            runtime={"two": "ready"}, host=None, audit=[],
            send_approved=lambda cid: True)
        out = wf.run_stage("design", "p", job_id="J2")
        self.assertEqual(out["reason_code"], "send_not_approved")
        self.assertEqual(fake.calls, [])

    def test_local_probe_claim_is_single_under_concurrency(self):
        grant = consent_mod.grant_consent(self.store, "local_probe", ["claude"],
                                          self.profile, now=NOW)
        results = []
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait(10)
            results.append(consent_mod.claim_grant(
                self.store, self.profile, grant["id"], now=NOW))
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(results.count(True), 1)

    def test_revoke_before_claim_blocks_and_revoke_after_is_not_lost(self):
        grant = consent_mod.grant_consent(self.store, "local_probe", ["claude"],
                                          self.profile, now=NOW)
        self.assertEqual(consent_mod.revoke_consent(self.store, [grant["id"]]), 1)
        self.assertFalse(consent_mod.claim_grant(
            self.store, self.profile, grant["id"], now=NOW))
        # 並行する付与と取消しが互いの更新を失わせない
        grants = [consent_mod.grant_consent(
            self.store, "auth_check", ["c1"], self.profile, now=NOW)
            for _ in range(6)]

        def revoke(g):
            consent_mod.revoke_consent(self.store, [g["id"]])
        threads = [threading.Thread(target=revoke, args=(g,)) for g in grants]
        extra = [threading.Thread(target=consent_mod.grant_consent,
                                  args=(self.store, "send", ["c2"],
                                        self.profile), kwargs={"now": NOW})
                 for _ in range(6)]
        for t in threads + extra:
            t.start()
        for t in threads + extra:
            t.join(30)
        data = self.store.load_consent()["grants"]
        by_kind = {}
        for g in data:
            by_kind.setdefault(g["kind"], []).append(g)
        self.assertTrue(all(g["revoked"] for g in by_kind["auth_check"]))
        self.assertEqual(len(by_kind["send"]), 6)  # 付与が取消しで消えていない

    def test_identity_unknown_or_missing_blocks_and_changed_is_not_sent(self):
        for verdict, reason in ((None, "identity_unknown"),
                                ("bad", "identity_unknown")):
            fake = FakeExecutors()
            wf = StageWorkflow(
                design_profile(), executors=fake.mapping("a", "b"),
                runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
                send_approved={"one", "two"},
                identity_check=lambda cid, v=verdict: v)
            out = wf.run_stage("design", "p", job_id="J")
            self.assertEqual(out["reason_code"], reason)
            self.assertEqual(fake.calls, [])
        fake = FakeExecutors()
        wf = StageWorkflow(
            design_profile(), executors=fake.mapping("a", "b"),
            runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
            send_approved={"one", "two"}, identity_check=lambda cid: False)
        out = wf.run_stage("design", "p", job_id="J")
        self.assertEqual(out["reason_code"], "binary_changed")
        self.assertEqual(fake.calls, [])

    def test_vm_generation_change_between_plan_and_call_blocks(self):
        fake = FakeExecutors()
        state = {"gen": 1}
        wf = StageWorkflow(
            design_profile(), executors=fake.mapping("a", "b"),
            runtime={"a": "ready", "b": "ready"}, host=None, audit=[],
            send_approved={"one", "two"}, vm_generation=1,
            generation_check=lambda: state["gen"] == 1)
        state["gen"] = 2  # import で VM が入れ替わった
        out = wf.run_stage("design", "p", job_id="J")
        self.assertEqual(out["reason_code"], "vm_generation_changed")
        self.assertEqual(fake.calls, [])

    def test_import_bumps_generation_and_clears_local_state_atomically(self):
        store = ProfileStore(self.root, "imp")
        profile = copy.deepcopy(design_profile())
        profile["revision"] = 0
        store.save(profile, expected_revision=0)
        store.save_local_state("runtime", {"candidates": {"a": "ready"}})
        before = store.vm_generation()
        store.import_profile(copy.deepcopy(profile), expected_revision=1)
        self.assertEqual(store.vm_generation(), before + 1)
        self.assertIsNone(store.load_runtime())

    def test_ready_state_is_bound_to_model_effort_and_reverify_overwrites(self):
        sys.path.insert(0, ROOT)
        import importlib
        model_setup = importlib.import_module("scripts.model_setup")
        from agent_large.airoute import discovery
        store = ProfileStore(self.root, "bind")
        ctx = {"store": store, "discovery": discovery, "scope": "bind",
               "now": None}
        profile = design_profile()
        model_setup._save_runtime(ctx, profile, {"a": "ready", "b": "ready"})
        self.assertEqual(model_setup._runtime_map(ctx, profile),
                         {"a": "ready", "b": "ready"})
        changed_model = copy.deepcopy(profile)
        changed_model["candidates"]["a"]["model"] = "model-other"
        self.assertNotIn("a", model_setup._runtime_map(ctx, changed_model))
        changed_effort = copy.deepcopy(profile)
        changed_effort["roles"]["design"]["effort"] = "max"
        self.assertNotIn("a", model_setup._runtime_map(ctx, changed_effort))
        changed_billing = copy.deepcopy(profile)
        changed_billing["connections"]["one"]["billing"] = "metered"
        self.assertNotIn("a", model_setup._runtime_map(ctx, changed_billing))
        # 再確認が unverified に戻ったら以前の ready は残らない
        model_setup._save_runtime(ctx, profile, {"a": "unverified"})
        self.assertEqual(model_setup._runtime_map(ctx, profile).get("a"),
                         "unverified")
        # 束縛情報の無い旧形式の ready は使わない
        store.save_runtime({"candidates": {"a": "ready"}})
        self.assertNotIn("a", model_setup._runtime_map(ctx, profile))

    def test_send_consent_is_reread_at_call_time(self):
        sys.path.insert(0, ROOT)
        import importlib
        model_setup = importlib.import_module("scripts.model_setup")
        from agent_large.airoute import discovery
        store = ProfileStore(self.root, "send")
        profile = design_profile()
        profile["revision"] = 0
        saved = store.save(profile, expected_revision=0)
        ctx = {"store": store, "discovery": discovery, "consent": consent_mod,
               "scope": "send", "now": None}
        grant = consent_mod.grant_consent(store, "send", ["one"], saved,
                                          now=None)
        authority = model_setup._send_allowed_now(ctx, saved)

        def req(conn, model):
            return ExecutionRequest(
                user_id="send", stage="design", operation_id="op-" + conn,
                connection=conn, model=model, effort=None,
                body_sha256=body_digest("p"), cost_condition="subscription_only")
        self.assertIs(type(authority), consent_mod.ConsentAuthority)
        self.assertTrue(authority.verify(req("one", "model-a")))
        self.assertFalse(authority.verify(req("two", "model-b")))
        consent_mod.revoke_consent(store, [grant["id"]])  # 呼出直前の取消し
        self.assertFalse(authority.verify(req("one", "model-a")))


# ---------------------------------------------------------------- P0-05
class MuseRequestTest(TmpCase):
    def wf(self, store, **kw):
        profile = kw.pop("profile", None) or design_profile()
        profile["roles"]["design"].update(target=MUSE_TARGET, effort=None)
        return StageWorkflow(profile, executors={}, runtime={}, host=None,
                             audit=[], pending_store=store, user_id="u1",
                             vm_generation=kw.pop("vm", 1),
                             now_fn=kw.pop("now_fn", lambda: NOW), **kw)

    def issue(self, wf, prompt="p", job="J"):
        out = wf.run_stage("design", prompt, job_id=job)
        return out["request"]["request_id"]

    def test_concurrent_receive_from_other_processes_accepts_once(self):
        store = ProfileStore(self.root, "u1")
        rid = self.issue(self.wf(store))
        results = []
        barrier = threading.Barrier(6)

        def worker():
            wf = self.wf(ProfileStore(self.root, "u1"))  # 別インスタンス
            barrier.wait(10)
            results.append(wf.resume_host_result(rid, "answer")["reason_code"]
                           or "ok")
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count("duplicate_result"), 5)

    def test_expired_reissue_and_completed_id_is_never_reused(self):
        store = ProfileStore(self.root, "u1")
        clock = {"t": NOW}
        wf = self.wf(store, now_fn=lambda: clock["t"])
        first = self.issue(wf)
        self.assertEqual(self.issue(wf), first)  # 未完了・未失効なら同じ依頼
        clock["t"] += StageWorkflow.PENDING_TTL_SECONDS + 1
        expired = wf.resume_host_result(first, "late")
        self.assertEqual(expired["reason_code"], "request_expired")
        second = self.issue(wf)  # 期限切れ後は新しい発行
        self.assertNotEqual(second, first)
        self.assertEqual(wf.resume_host_result(second, "done")["status"], "ok")
        # 安全側更新 (P0-05 第4回): 同じ入力で完了済みの Muse 工程は再発行せず保留する
        again = wf.run_stage("design", "p", job_id="J")
        self.assertEqual(again["status"], "held")
        self.assertEqual(again["reason_code"], "stage_already_completed")
        # 別入力での明示的な再発行は新しいIDになり、完了済みIDは再利用されない
        third = self.issue(wf, prompt="p-v2")
        self.assertNotIn(third, (first, second))
        data = store.load_pending()["requests"]
        self.assertEqual(data[second]["state"], "completed")  # 完了記録は不変

    def test_changed_body_gets_different_request(self):
        store = ProfileStore(self.root, "u1")
        wf = self.wf(store)
        a = self.issue(wf, prompt="body-1")
        b = self.issue(wf, prompt="body-2")  # 同一ジョブで本文だけ変更
        self.assertNotEqual(a, b)
        # 古い入力の結果は新しい依頼の入力ダイジェストと食い違えば拒否
        rec_b = store.load_pending()["requests"][b]
        mismatch = wf.resume_host_result(a, "x",
                                         input_digest=rec_b["input_digest"])
        self.assertEqual(mismatch["reason_code"], "request_mismatch")

    def test_old_vm_user_and_revision_results_are_rejected(self):
        store = ProfileStore(self.root, "u1")
        rid = self.issue(self.wf(store, vm=1))
        old_vm = self.wf(store, vm=2).resume_host_result(rid, "x")
        self.assertEqual(old_vm["reason_code"], "request_vm_mismatch")
        other_user = StageWorkflow(
            design_profile(), executors={}, runtime={}, host=None, audit=[],
            pending_store=store, user_id="someone-else", vm_generation=1,
            now_fn=lambda: NOW).resume_host_result(rid, "x")
        self.assertEqual(other_user["reason_code"], "request_user_mismatch")
        profile = design_profile()
        profile["revision"] = 99  # 設定変更後の受領
        changed = self.wf(store, profile=profile).resume_host_result(rid, "x")
        self.assertEqual(changed["reason_code"], "request_revision_mismatch")
        empty = self.wf(store).resume_host_result(rid, "   ")
        self.assertEqual(empty["reason_code"], "empty_answer")
        # 拒否では消費されず、正しい受領はまだ通る
        self.assertEqual(self.wf(store).resume_host_result(rid, "ok")["status"],
                         "ok")

    def test_implementation_actual_survives_restart_for_review_independence(self):
        store = ProfileStore(self.root, "u1")
        profile = design_profile()
        profile["require_distinct_reviewer"] = True
        wf = StageWorkflow(profile, executors={}, runtime={}, host=None,
                           audit=[], pending_store=store, user_id="u1",
                           vm_generation=1)
        wf.set_implementation_actual("a", job_id="J")  # 実際の担当は a (設定は b)
        again = StageWorkflow(copy.deepcopy(profile), executors={}, runtime={},
                              host=None, audit=[], pending_store=store,
                              user_id="u1", vm_generation=1)
        self.assertEqual(again._implementation_actual_for("J"), "a")
        # 実際の担当 a と同じ a にレビューさせない
        self.assertEqual(again._distinct_block("review", "a", "J"),
                         "reviewer_not_distinct")

    def test_resume_never_runs_external_executor(self):
        sys.path.insert(0, ROOT)
        import importlib
        model_setup = importlib.import_module("scripts.model_setup")
        calls = []
        store = ProfileStore(self.root, "resume")
        profile = design_profile()
        profile["revision"] = 0
        store.save(profile, expected_revision=0)
        out, code = model_setup.run_operation(
            "resume",
            {"role": "design", "prompt": "p", "job_id": "J",
             "request_id": "req-unknown", "host_result": "answer"},
            root=str(self.root), scope="resume",
            executors={"a": lambda s, p: calls.append(1) or "x"},
            runtime={"a": "ready"}, host_consent=None)
        self.assertEqual(calls, [])  # 照合目的の再開で外部実行へ進まない
        self.assertNotEqual(code, 0)

    def test_disabled_role_is_not_revived_by_override_and_muse_only_closes_external(self):
        profile = design_profile()
        profile["roles"]["extra"] = {"mode": "manual", "target": "a",
                                     "effort": "high", "enabled": False,
                                     "on_unavailable": "ask"}
        fake = FakeExecutors()
        wf = staged_workflow(profile, fake)
        out = wf.run_stage("extra", "p", job_id="J",
                           override={"target": "b", "enabled": True})
        self.assertEqual(out["reason_code"], "role_disabled")
        self.assertEqual(fake.calls, [])
        out = wf.run_stage("extra", "p", job_id="J", override="b")
        self.assertEqual(out["reason_code"], "role_disabled")
        self.assertEqual(fake.calls, [])
        muse_only = design_profile()
        muse_only["muse_only"] = True  # 既存の外部候補が残っていても閉じる
        fake = FakeExecutors()
        wf = staged_workflow(muse_only, fake)
        for override in (None, "b", {"target": "a"}):
            out = wf.run_stage("design", "p", job_id="J", override=override)
            self.assertEqual(out["status"], "held", override)
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
