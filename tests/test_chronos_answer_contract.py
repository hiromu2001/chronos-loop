"""公開Python APIの回答本文の返却値契約のテスト。

契約: 回答本文は resume 時 (resume_host_result の戻り値) または新規実行完了時に
受け取る。完了済み再利用では本文を再取得できず answer=None・answer_available=False、
answer_ref で参照を示す。監査ログに本文は残さない。

実モデルへは接続しない (ホスト専用プロファイルと架空データのみ)。
"""
from __future__ import annotations

import json
import unittest

from agent_large.airoute.workflow import StageWorkflow

ROLES = ("design", "implementation", "review")
PROMPTS = dict(design="設計する", implementation="実装する", review="確認する")
BODIES = dict(design="設計本文ZZ1", implementation="実装本文ZZ2",
              review="確認本文ZZ3")


def _host_profile():
    return {
        "schema_version": 1, "revision": 0, "preference": "balanced",
        "allow_metered": False, "require_distinct_reviewer": False,
        "muse_only": True, "connections": {}, "candidates": {},
        "roles": {role: {"mode": "manual", "target": "@muse",
                         "effort": None, "on_unavailable": "ask"}
                  for role in ROLES},
    }


def _complete_all(flow, job_id="j"):
    """3段をホスト経由で完了させ、各 resume の戻り値を返す。"""
    resumed = {}
    for role in ROLES:
        out = flow.run_pipeline(PROMPTS, job_id)
        req = out["stages"][role]["request"]["request_id"]
        resumed[role] = flow.resume_host_result(req, BODIES[role])
    return resumed


class AnswerContractTest(unittest.TestCase):
    def test_resume_returns_body_with_available_and_ref(self):
        flow = StageWorkflow(_host_profile())
        resumed = _complete_all(flow)
        for role in ROLES:
            r = resumed[role]
            self.assertEqual(r["status"], "ok")
            self.assertEqual(r["answer"], BODIES[role])
            self.assertIs(r["answer_available"], True)
            self.assertTrue(r["answer_ref"])
            self.assertNotIn(BODIES[role], r["answer_ref"])

    def test_reused_pipeline_has_none_not_empty_string(self):
        flow = StageWorkflow(_host_profile())
        resumed = _complete_all(flow)
        again = flow.run_pipeline(PROMPTS, "j")
        self.assertEqual(again["status"], "ok")
        for role in ROLES:
            st = again["stages"][role]
            self.assertEqual(st["reason_code"], "reused_completed")
            self.assertIsNone(st["answer"])
            self.assertIs(st["answer_available"], False)
            self.assertTrue(st["answer_ref"])
        self.assertIsNone(again["answer"])
        self.assertNotEqual(again["answer"], "")
        self.assertIs(again["answer_available"], False)
        self.assertTrue(again["answer_ref"])
        # 参照は完了記録を指し、resume 時のものと一致する
        self.assertEqual(again["answer_ref"], resumed["review"]["answer_ref"])
        # 本文を含まない (本文そのものも本文由来の値も使わない)
        blob = json.dumps(again, ensure_ascii=False)
        for body in BODIES.values():
            self.assertNotIn(body, blob)

    def test_audit_log_never_contains_body(self):
        flow = StageWorkflow(_host_profile())
        _complete_all(flow)
        flow.run_pipeline(PROMPTS, "j")
        blob = json.dumps(list(flow.audit), ensure_ascii=False, default=str)
        self.assertTrue(blob)
        for body in BODIES.values():
            self.assertNotIn(body, blob)

    def test_incomplete_pipeline_has_no_answer(self):
        flow = StageWorkflow(_host_profile())
        out = flow.run_pipeline(PROMPTS, "j")
        self.assertEqual(out["reason_code"], "pending_host")
        self.assertIsNone(out["answer"])
        self.assertIs(out["answer_available"], False)
        self.assertEqual(out["answer_ref"], "")
        st = out["stages"]["design"]
        self.assertIsNone(st["answer"])
        self.assertIs(st["answer_available"], False)

    def test_fresh_pipeline_run_returns_body_then_reuse_has_none(self):
        """偽の実行器で3段を新規実行 → 本文あり。再呼び出しは再利用で再送なし。"""
        from tests.test_model_workflow import (
            FakeExecutors, design_profile, workflow)
        fake = FakeExecutors()
        wf = workflow(design_profile(), fake)
        prompts = dict(design="要求", implementation="設計案", review="差分")
        first = wf.run_pipeline(prompts, job_id="job-1", diff_id="d1")
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["answer"], "a:review の成果")
        self.assertIs(first["answer_available"], True)
        self.assertTrue(first["answer_ref"])
        self.assertNotIn(first["answer"], first["answer_ref"])
        for role in ROLES:
            self.assertIs(first["stages"][role]["answer_available"], True)
        sent = len(fake.calls)
        second = wf.run_pipeline(prompts, job_id="job-1", diff_id="d1")
        self.assertEqual(second["status"], "ok")
        self.assertIsNone(second["answer"])
        self.assertIs(second["answer_available"], False)
        self.assertEqual(second["answer_ref"], first["answer_ref"])
        self.assertEqual(len(fake.calls), sent)  # 実LLMへ再送しない
        for role in ROLES:
            self.assertEqual(second["stages"][role]["reason_code"],
                             "reused_completed")

    def test_fresh_completion_returns_body(self):
        """新規実行 (_succeed 経路) で完了したときは本文が answer に入る。"""
        flow = StageWorkflow(_host_profile())
        res = flow._succeed(
            role="review", desired="@muse", actual="@muse",
            answer=BODIES["review"], job_id="fresh", stage_id="review",
            attempts=["@muse"], on_unavailable="ask")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["answer"], BODIES["review"])
        self.assertIs(res["answer_available"], True)
        self.assertTrue(res["answer_ref"])
        self.assertNotIn(BODIES["review"], res["answer_ref"])

    def test_genuinely_empty_answer_is_distinguishable_from_unavailable(self):
        flow = StageWorkflow(_host_profile())
        res = flow._succeed(
            role="design", desired="@muse", actual="@muse", answer="",
            job_id="e", stage_id="design", attempts=[], on_unavailable="ask")
        self.assertEqual(res["answer"], "")
        self.assertIs(res["answer_available"], True)


if __name__ == "__main__":
    unittest.main()
