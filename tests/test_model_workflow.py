"""工程ワークフローの受入試験 (設計書 §7 のうち実行・代替・保留・再開)。

偽の実行器で呼び出し先・思考量・回数を捕捉する。実外部AIは呼ばない。
対応: 02 06 07 08 09 10 11 12 15(旧結果) とアダプター登録簿の分離。
"""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from agent_large.airoute import (
    MUSE_TARGET, AdapterRegistry, DefinitiveUnavailable, ExecutorResult,
    RateLimited, UnknownResultError,
)
from tests.consent_helper import StageWorkflow as _StageWorkflow
from agent_large.airoute.journal import OperationJournal


def StageWorkflow(*args, **kwargs):  # noqa: N802
    """単段の隔離試験用: 工程順の強制を明示的に外す (P0-05)。

    本番の既定は strict_order=True。ここでは1工程だけを単独で試すため、
    試験側が明示的に外している (工程順そのものの試験は別ファイルで strict)。"""
    kwargs.setdefault("strict_order", False)
    return _StageWorkflow(*args, **kwargs)

READY = {"a": "ready", "b": "ready"}


def design_profile():
    """設計書 §4.1: 設計A高(推奨) / 実装B標準(固定) / レビューA高(固定)。"""
    return {
        "schema_version": 1, "revision": 7, "preference": "balanced",
        "allow_metered": False, "require_distinct_reviewer": False,
        "connections": {
            "one": {"adapter": "demo_one", "billing": "subscription_only"},
            "two": {"adapter": "demo_two", "billing": "subscription_only"},
        },
        "candidates": {
            "a": {"connection": "one", "model": "model-a"},
            "b": {"connection": "two", "model": "model-b"},
        },
        "roles": {
            "design": {"mode": "muse_recommended", "target": "a",
                       "effort": "high", "on_unavailable": "ask"},
            "implementation": {"mode": "manual", "target": "b",
                               "effort": "medium", "on_unavailable": "wait"},
            "review": {"mode": "manual", "target": "a", "effort": "high",
                       "on_unavailable": "ask"},
        },
    }


def muse_only_profile():
    profile = design_profile()
    profile["connections"] = {}
    profile["candidates"] = {}
    profile["muse_only"] = True
    profile["roles"] = {
        role: {"mode": "manual", "target": MUSE_TARGET, "effort": None,
               "on_unavailable": "ask"}
        for role in ("design", "implementation", "review")}
    return profile


class FakeExecutors:
    """候補IDごとの偽実行器。呼び出し (spec, prompt) を全部記録する。"""

    def __init__(self, failures=None):
        self.calls = []
        self.failures = failures or {}  # candidate_id -> 例外

    def executor(self, candidate_id):
        def run(spec, prompt):
            self.calls.append((dict(spec), prompt))
            failure = self.failures.get(candidate_id)
            if failure is not None:
                raise failure
            return ExecutorResult(
                status="ok",
                answer=f"{candidate_id}:{spec['role']} の成果",
                sent=True)
        return run

    def mapping(self, *candidate_ids):
        return {cid: self.executor(cid) for cid in candidate_ids}

    def sequence(self):
        return [(spec["model"], spec.get("effort"))
                for spec, _ in self.calls]

    def candidates_called(self):
        return [spec["candidate_id"] for spec, _ in self.calls]


# 外部送信には send 許可が要る (段階制許可)。既存試験は許可済み前提。
SEND_APPROVED = {"one", "two", "three"}


def workflow(profile, fake, runtime=None, audit=None):
    # P0-04: 外部実行には永続ジャーナルが必須
    td = tempfile.mkdtemp(prefix="wf-test-")
    journal = OperationJournal(Path(td) / "journal.json")
    return StageWorkflow(profile, executors=fake.mapping("a", "b"),
                         runtime=READY if runtime is None else runtime,
                         host=None, audit=audit if audit is not None else [],
                         send_approved=SEND_APPROVED, journal=journal)


class PipelineTest(unittest.TestCase):
    def test_06_design_implementation_review_in_order_once_each(self):
        fake = FakeExecutors()
        audit = []
        wf = workflow(design_profile(), fake, audit=audit)
        result = wf.run_pipeline(
            {"design": "要求", "implementation": "設計案",
             "review": "差分を見て"}, job_id="job-1", diff_id="diff-42")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(fake.sequence(),
                         [("model-a", "high"), ("model-b", "medium"),
                          ("model-a", "high")])
        review_spec, review_prompt = fake.calls[2]
        self.assertEqual(review_spec["diff_id"], "diff-42")
        self.assertIn("diff-42", review_prompt)
        for role in ("design", "implementation", "review"):
            self.assertEqual(result["stages"][role]["status"], "ok")
        # 監査に本文・回答を残さない
        audit_text = json.dumps(audit, ensure_ascii=False)
        self.assertNotIn("要求", audit_text)
        self.assertNotIn("の成果", audit_text)

    def test_02_muse_only_pipeline_holds_at_first_stage(self):
        fake = FakeExecutors()
        wf = StageWorkflow(muse_only_profile(), executors={},
                           runtime={}, host=None, audit=[])
        result = wf.run_pipeline(
            {"design": "要求", "implementation": "設計案",
             "review": "差分"}, job_id="job-1")
        self.assertEqual(result["status"], "held")
        self.assertEqual(result["reason_code"], "pending_host")
        self.assertEqual(list(result["stages"]), ["design"])  # 後続なし
        self.assertEqual(fake.calls, [])

        request = result["stages"]["design"]["request"]
        # 別ジョブ・別工程の結果は受け取らない (消費もしない)
        mismatch = wf.resume_host_result(
            request["request_id"], "別人の結果", job_id="job-2",
            stage_id="design")
        self.assertEqual(mismatch["reason_code"], "request_mismatch")
        resumed = wf.resume_host_result(
            request["request_id"], "設計案", job_id="job-1",
            stage_id="design")
        self.assertEqual(resumed["status"], "ok")
        self.assertEqual(resumed["actual_target"], MUSE_TARGET)
        # 二重受領は拒否 (受入10)
        duplicate = wf.resume_host_result(
            request["request_id"], "設計案", job_id="job-1",
            stage_id="design")
        self.assertEqual(duplicate["status"], "held")
        self.assertEqual(duplicate["reason_code"], "duplicate_result")

    def test_15_unknown_or_stale_host_result_is_rejected(self):
        wf = StageWorkflow(muse_only_profile(), executors={},
                           runtime={}, host=None, audit=[])
        stale = wf.resume_host_result("req-old-vm", "旧VMの結果",
                                      job_id="job-1", stage_id="design")
        self.assertEqual(stale["status"], "held")
        self.assertEqual(stale["reason_code"], "unknown_request")

    def test_held_middle_stage_stops_pipeline(self):
        fake = FakeExecutors(failures={"b": RateLimited("limited")})
        wf = workflow(design_profile(), fake)
        result = wf.run_pipeline(
            {"design": "要求", "implementation": "設計案",
             "review": "差分"}, job_id="job-1")
        self.assertEqual(result["status"], "held")
        self.assertEqual(list(result["stages"]),
                         ["design", "implementation"])
        self.assertEqual(fake.candidates_called(), ["a", "b"])


class EffortAndUnavailableTest(unittest.TestCase):
    def test_07_effort_null_omits_the_argument(self):
        profile = design_profile()
        profile["roles"]["design"]["effort"] = None
        fake = FakeExecutors()
        wf = workflow(profile, fake)
        result = wf.run_stage("design", "要求", job_id="job-1")
        self.assertEqual(result["status"], "ok")
        spec, _ = fake.calls[0]
        self.assertNotIn("effort", spec)  # 指定なしは引数自体を省略
        wf.run_stage("implementation", "設計案", job_id="job-1")
        self.assertEqual(fake.calls[1][0]["effort"], "medium")

    def _implementation_unavailable(self, on_unavailable, alternatives=None):
        profile = design_profile()
        entry = {"mode": "manual", "target": "b", "effort": "medium",
                 "on_unavailable": on_unavailable}
        if alternatives:
            entry["alternatives"] = alternatives
        profile["roles"]["implementation"] = entry
        fake = FakeExecutors(failures={"b": RateLimited("limited")})
        return profile, fake, workflow(profile, fake)

    def test_08_ask_and_wait_call_no_other_model(self):
        for rule in ("ask", "wait"):
            with self.subTest(rule=rule):
                _, fake, wf = self._implementation_unavailable(rule)
                result = wf.run_stage("implementation", "設計案",
                                      job_id="job-1")
                self.assertEqual(result["status"], "held")
                self.assertEqual(result["reason_code"], "limited")
                self.assertEqual(result["on_unavailable"], rule)
                self.assertEqual(fake.candidates_called(), ["b"])

    def test_08_fallback_uses_only_the_designated_order(self):
        _, fake, wf = self._implementation_unavailable(
            "fallback", alternatives=[{"target": "a", "effort": "medium"}])
        result = wf.run_stage("implementation", "設計案", job_id="job-1")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["desired_target"], "b")
        self.assertEqual(result["actual_target"], "a")
        self.assertEqual(fake.candidates_called(), ["b", "a"])
        self.assertEqual(fake.calls[1][0]["effort"], "medium")

    def test_08_muse_rule_hands_over_to_host(self):
        _, fake, wf = self._implementation_unavailable("muse")
        result = wf.run_stage("implementation", "設計案", job_id="job-1")
        self.assertEqual(result["status"], "held")
        self.assertEqual(result["reason_code"], "pending_host")
        self.assertEqual(fake.candidates_called(), ["b"])  # 他モデル0回
        resumed = wf.resume_host_result(
            result["request"]["request_id"], "実装結果", job_id="job-1",
            stage_id="implementation")
        self.assertEqual(resumed["status"], "ok")
        self.assertEqual(resumed["actual_target"], MUSE_TARGET)

    def test_08_unverified_primary_can_fall_back(self):
        profile = design_profile()
        profile["roles"]["implementation"] = {
            "mode": "manual", "target": "b", "effort": "medium",
            "on_unavailable": "fallback",
            "alternatives": [{"target": "a", "effort": "medium"}]}
        fake = FakeExecutors()
        wf = workflow(profile, fake,
                      runtime={"a": "ready", "b": "unverified"})
        result = wf.run_stage("implementation", "設計案", job_id="job-1")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["actual_target"], "a")
        self.assertEqual(fake.candidates_called(), ["a"])  # bへは未送信


class GateTest(unittest.TestCase):
    def test_09_unknown_role_and_candidate_call_nothing(self):
        fake = FakeExecutors()
        wf = workflow(design_profile(), fake)
        result = wf.run_stage("judge_chain", "x", job_id="job-1")
        self.assertEqual((result["status"], result["reason_code"]),
                         ("held", "unknown_role"))
        result = wf.run_stage("review", "x", job_id="job-1",
                              override={"target": "ghost"})
        self.assertEqual(result["reason_code"], "unknown_candidate")
        self.assertEqual(fake.calls, [])

    def test_09_billing_unknown_never_falls_back(self):
        profile = design_profile()
        profile["connections"]["three"] = {"adapter": "demo_three",
                                           "billing": "unknown"}
        profile["candidates"]["c"] = {"connection": "three",
                                      "model": "model-c"}
        profile["roles"]["implementation"] = {
            "mode": "manual", "target": "c", "effort": "medium",
            "on_unavailable": "fallback",
            "alternatives": [{"target": "a", "effort": "medium"}]}
        fake = FakeExecutors()
        wf = StageWorkflow(profile, executors=fake.mapping("a", "b", "c"),
                           runtime={"a": "ready", "b": "ready",
                                    "c": "ready"},
                           host=None, audit=[], send_approved=SEND_APPROVED)
        result = wf.run_stage("implementation", "x", job_id="job-1")
        self.assertEqual((result["status"], result["reason_code"]),
                         ("held", "billing_unknown"))
        self.assertEqual(fake.calls, [])  # 料金不明では自動代替しない

    def test_09_metered_not_allowed_and_limited_runtime_hold(self):
        profile = design_profile()
        profile["connections"]["two"]["billing"] = "metered"
        fake = FakeExecutors()
        wf = workflow(profile, fake)
        result = wf.run_stage("implementation", "x", job_id="job-1")
        self.assertEqual(result["reason_code"], "billing_metered_not_allowed")
        self.assertEqual(fake.calls, [])

        fake = FakeExecutors()
        wf = workflow(design_profile(), fake,
                      runtime={"a": "ready", "b": "limited"})
        result = wf.run_stage("implementation", "x", job_id="job-1")
        self.assertEqual((result["status"], result["reason_code"]),
                         ("held", "limited"))
        self.assertEqual(fake.calls, [])  # 上限中は送信しない

    def test_09_disabled_extra_role_is_not_called(self):
        profile = design_profile()
        profile["roles"]["tests"] = {"mode": "manual", "target": "b",
                                     "effort": "high",
                                     "on_unavailable": "ask",
                                     "enabled": False}
        fake = FakeExecutors()
        wf = workflow(profile, fake)
        result = wf.run_stage("tests", "x", job_id="job-1")
        self.assertEqual(result["status"], "held")
        self.assertEqual(fake.calls, [])


class UnknownResultTest(unittest.TestCase):
    def test_10_unknown_result_never_falls_back_or_resends(self):
        profile = design_profile()
        profile["roles"]["implementation"] = {
            "mode": "manual", "target": "b", "effort": "medium",
            "on_unavailable": "fallback",
            "alternatives": [{"target": "a", "effort": "medium"}]}
        fake = FakeExecutors(failures={"b": UnknownResultError()})
        wf = workflow(profile, fake)
        result = wf.run_stage("implementation", "設計案", job_id="job-1")
        self.assertEqual((result["status"], result["reason_code"]),
                         ("held", "unknown_result"))
        self.assertEqual(fake.candidates_called(), ["b"])  # 代替0回
        # 同一ジョブの再開でも、結果確認前に再送しない (受入10)
        again = wf.run_stage("implementation", "設計案", job_id="job-1")
        self.assertEqual(again["status"], "held")
        self.assertEqual(again["reason_code"], "unknown_result")
        self.assertEqual(fake.candidates_called(), ["b"])

    def test_10_sent_unavailable_is_treated_as_unknown(self):
        profile = design_profile()
        profile["roles"]["implementation"] = {
            "mode": "manual", "target": "b", "effort": "medium",
            "on_unavailable": "fallback",
            "alternatives": [{"target": "a", "effort": "medium"}]}
        fake = FakeExecutors(failures={
            "b": DefinitiveUnavailable("unavailable", sent=True)})
        wf = workflow(profile, fake)
        result = wf.run_stage("implementation", "x", job_id="job-1")
        self.assertEqual(result["reason_code"], "unknown_result")
        self.assertEqual(fake.candidates_called(), ["b"])


class DistinctReviewerTest(unittest.TestCase):
    def _journal(self):
        # P0-04: 外部実行には永続ジャーナルが必須 (安全側の期待値更新)
        return OperationJournal(Path(tempfile.mkdtemp(prefix="wf-test-"))
                                / "journal.json")

    def _profile_with_alias(self, require_distinct):
        profile = design_profile()
        profile["require_distinct_reviewer"] = require_distinct
        profile["candidates"]["b_alias"] = {"connection": "two",
                                            "model": "model-b"}
        profile["roles"]["review"] = {"mode": "manual",
                                      "target": "b_alias",
                                      "effort": "high",
                                      "on_unavailable": "ask"}
        return profile

    def test_11_same_model_review_allowed_when_not_required(self):
        fake = FakeExecutors()
        wf = StageWorkflow(self._profile_with_alias(False),
                           executors=fake.mapping("a", "b", "b_alias"),
                           runtime={**READY, "b_alias": "ready"},
                           host=None, audit=[], send_approved=SEND_APPROVED,
                           journal=self._journal())
        wf.run_stage("implementation", "設計案", job_id="job-1")
        result = wf.run_stage("review", "差分", job_id="job-1",
                              diff_id="diff-1")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["actual_target"], "b_alias")

    def test_11_distinct_required_holds_same_model_alias(self):
        fake = FakeExecutors()
        wf = StageWorkflow(self._profile_with_alias(True),
                           executors=fake.mapping("a", "b", "b_alias"),
                           runtime={**READY, "b_alias": "ready"},
                           host=None, audit=[], send_approved=SEND_APPROVED,
                           journal=self._journal())
        wf.run_stage("implementation", "設計案", job_id="job-1")
        result = wf.run_stage("review", "差分", job_id="job-1",
                              diff_id="diff-1")
        self.assertEqual(result["status"], "held")
        self.assertEqual(result["reason_code"], "reviewer_not_distinct")
        self.assertEqual(fake.candidates_called(), ["b"])  # レビュー0回

    def test_11_distinct_uses_actual_implementation_target(self):
        # 代替で実装担当がAに変わったら、レビューAは同一モデルになる
        profile = design_profile()
        profile["require_distinct_reviewer"] = True
        profile["roles"]["implementation"] = {
            "mode": "manual", "target": "b", "effort": "medium",
            "on_unavailable": "fallback",
            "alternatives": [{"target": "a", "effort": "medium"}]}
        fake = FakeExecutors(failures={"b": RateLimited("limited")})
        wf = workflow(profile, fake)
        impl = wf.run_stage("implementation", "設計案", job_id="job-1")
        self.assertEqual(impl["actual_target"], "a")
        result = wf.run_stage("review", "差分", job_id="job-1",
                              diff_id="diff-1")
        self.assertEqual(result["status"], "held")
        self.assertEqual(result["reason_code"], "reviewer_not_distinct")

    def test_11_unknown_identity_holds_when_distinct_required(self):
        profile = design_profile()
        profile["require_distinct_reviewer"] = True
        profile["candidates"]["a_elsewhere"] = {"connection": "two",
                                                "model": "model-a"}
        fake = FakeExecutors()
        wf = StageWorkflow(profile,
                           executors=fake.mapping("a", "b", "a_elsewhere"),
                           runtime={**READY, "a_elsewhere": "ready"},
                           host=None, audit=[], send_approved=SEND_APPROVED)
        wf.set_implementation_actual("a_elsewhere", job_id="job-1")
        result = wf.run_stage("review", "差分", job_id="job-1",
                              diff_id="diff-1")
        self.assertEqual(result["status"], "held")
        self.assertEqual(result["reason_code"],
                         "reviewer_identity_unknown")
        self.assertEqual(fake.calls, [])


class OverrideTest(unittest.TestCase):
    def test_12_override_applies_to_one_job_only(self):
        profile = design_profile()
        before = copy.deepcopy(profile)
        fake = FakeExecutors()
        wf = workflow(profile, fake)
        changed = wf.run_stage("review", "差分", job_id="job-1",
                               override={"target": "b"}, diff_id="diff-1")
        self.assertEqual(changed["actual_target"], "b")
        normal = wf.run_stage("review", "差分", job_id="job-2",
                              diff_id="diff-2")
        self.assertEqual(normal["actual_target"], "a")  # 通常設定に戻る
        self.assertEqual(profile, before)  # 設定本体は不変

    def test_12_override_to_muse_holds_then_resumes(self):
        fake = FakeExecutors()
        wf = workflow(design_profile(), fake)
        held = wf.run_stage("review", "差分", job_id="job-1",
                            override=MUSE_TARGET, diff_id="diff-1")
        self.assertEqual(held["reason_code"], "pending_host")
        self.assertEqual(fake.calls, [])
        resumed = wf.resume_host_result(
            held["request"]["request_id"], "レビュー結果",
            job_id="job-1", stage_id="review")
        self.assertEqual(resumed["status"], "ok")
        normal = wf.run_stage("review", "差分", job_id="job-2",
                              diff_id="diff-2")
        self.assertEqual(normal["actual_target"], "a")


class AdapterRegistryTest(unittest.TestCase):
    def test_16_prepare_and_verify_only_touch_selected_connection(self):
        registry = AdapterRegistry()
        profile = design_profile()
        plan = registry.plan_prepare("one", profile)
        self.assertTrue(plan["plan_only"])
        self.assertFalse(plan["supported"])  # 未登録は対応済みと書かない
        self.assertEqual(plan["candidates"], ["a"])
        verified = registry.verify("one", profile)
        self.assertEqual(verified["status"], "unverified")
        self.assertFalse(verified["verified"])

    def test_registered_adapter_verify_and_execute(self):
        registry = AdapterRegistry()
        calls = []

        def verify_fn(connection_id, profile):
            calls.append(("verify", connection_id))
            # 安全側更新 (P0-03): 接続単位の ready は配布されないため候補別に返す
            return {"status": "ready", "candidates": {"a": "ready"}}

        def executor(spec, prompt):
            calls.append(("execute", spec["candidate_id"]))
            return ExecutorResult(status="ok", answer="ok", sent=True)

        # 外部実行器はゲートなしでは呼べない (Astra P0-02)。ローカル宣言した
        # 模擬実行器だけがゲート未指定で動く。
        from agent_large.airoute.execgate import mark_local
        registry.register("demo_one", mark_local(executor),
                          supported_efforts=("high", "medium"),
                          install_plan={"steps": ["install demo_one"]},
                          verify_fn=verify_fn)
        profile = design_profile()
        plan = registry.plan_prepare("one", profile)
        self.assertTrue(plan["supported"])
        self.assertEqual(plan["steps"], ["install demo_one"])
        verified = registry.verify("one", profile)
        self.assertEqual(verified["status"], "ready")
        self.assertEqual(verified["runtime"], {"a": "ready"})
        # 未選択の接続twoは探索・照合していない
        self.assertEqual(calls, [("verify", "one")])
        result = registry.execute("demo_one", {"candidate_id": "a"}, "x")
        self.assertTrue(result.ok)
        missing = registry.execute("demo_two", {"candidate_id": "b"}, "x")
        self.assertEqual(missing.status, "held")
        self.assertFalse(missing.sent)

    def test_unsupported_effort_is_reported_not_sent(self):
        registry = AdapterRegistry()
        registry.register("demo_one", lambda spec, prompt: "ok",
                          supported_efforts=("low",),
                          verify_fn=lambda cid, profile: {"status": "ready"})
        verified = registry.verify("one", design_profile())
        self.assertEqual(verified["status"], "unsupported")
        self.assertEqual(verified["reason_code"], "unsupported_effort")


if __name__ == "__main__":
    unittest.main()
