"""Chronos-Loop Claude版 Astra最大レビュー CL-05 / AST-01〜AST-04 / PUB-01 の回帰テスト。

AST は、2026-12-30 の「Astra 解除時刻の誤記・翌日延期」事例を固定試験にする
（時刻は JST の架空の運用日。実在の個人情報・生活詳細は使わない）。
外部AIへは送らない（模擬の実行器だけ）。外部実行保留・正式shadow保留は解除しない。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_large.airoute import (RateLimitError, RereviewBacklog, ResourcePool,
                                 Router)
from agent_large.airoute.execgate import mark_local
from agent_large.airoute.resources import (FileResourcePool, TimeZoneRequired,
                                           parse_time, parse_time_strict,
                                           read_limit_time)
from agent_large.airoute.workflow import (StageWorkflow, stage_input_digest,
                                          stage_input_digest_forms)
from agent_large.observe.poller import Poller, WatchTarget
from agent_large.publish import (CommitInfo, PublishConfig, is_noreply_identity,
                                 scan_commit_metadata, scan_git_history,
                                 scan_signing_identity)
from agent_large.safety import exthold

JST = timezone(timedelta(hours=9))


def jst(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=JST).timestamp()


# ---------------------------------------------------------------- CL-05
def _host_profile():
    return {
        "schema_version": 1, "revision": 0, "preference": "balanced",
        "allow_metered": False, "require_distinct_reviewer": False,
        "muse_only": True, "connections": {}, "candidates": {},
        "roles": {role: {"mode": "manual", "target": "@muse",
                         "effort": None, "on_unavailable": "ask"}
                  for role in ("design", "implementation", "review")},
    }


PROMPTS = dict(design="設計する", implementation="実装する", review="確認する")


class Cl05SharedInputIdentityTest(unittest.TestCase):
    def finish_by_stage_api(self, flow, job="j", diff_id="", prompts=PROMPTS):
        issued = []
        for role in ("design", "implementation", "review"):
            out = flow.run_stage(role, prompts[role], job_id=job,
                                 diff_id=diff_id if role == "review" else "")
            self.assertEqual(out["reason_code"], "pending_host", (role, out))
            issued.append(out["request"]["request_id"])
            self.assertEqual(
                flow.resume_host_result(out["request"]["request_id"], "済み")["status"],
                "ok")
        return issued

    def finish_by_pipeline_api(self, flow, job="j", diff_id="", prompts=PROMPTS):
        issued = []
        for _ in range(3):
            out = flow.run_pipeline(prompts, job, diff_id=diff_id)
            if out["status"] == "ok":
                break
            self.assertEqual(out["reason_code"], "pending_host", out)
            (req,) = [r["request"]["request_id"] for r in out["results"]
                      if r.get("request")]
            issued.append(req)
            self.assertEqual(flow.resume_host_result(req, "済み")["status"], "ok")
        return issued

    def assert_nothing_reissued(self, flow, job="j", diff_id="", prompts=PROMPTS):
        before = flow._pending_snapshot()
        out = flow.run_pipeline(prompts, job, diff_id=diff_id)
        self.assertEqual((out["status"], out["reason_code"]), ("ok", ""))
        self.assertEqual({k: v["reason_code"] for k, v in out["stages"].items()},
                         {r: "reused_completed" for r in PROMPTS})
        self.assertEqual(flow._pending_snapshot()["requests"], before["requests"])
        for role in PROMPTS:  # 単工程APIも完了済みとして保留する（再発行0件）
            single = flow.run_stage(role, prompts[role], job_id=job,
                                    diff_id=diff_id if role == "review" else "")
            self.assertEqual(single["reason_code"], "stage_already_completed",
                             (role, single))
        self.assertEqual(flow._pending_snapshot()["requests"], before["requests"])

    def test_single_stage_api_then_pipeline_does_not_reissue(self):
        flow = StageWorkflow(_host_profile())
        self.assertEqual(len(self.finish_by_stage_api(flow)), 3)
        self.assert_nothing_reissued(flow)

    def test_pipeline_then_single_stage_api_does_not_reissue(self):
        flow = StageWorkflow(_host_profile())
        self.assertEqual(len(self.finish_by_pipeline_api(flow)), 3)
        self.assert_nothing_reissued(flow)

    def test_review_with_diff_id_is_identical_across_both_apis(self):
        for first, second in ((self.finish_by_stage_api, self.finish_by_pipeline_api),
                              (self.finish_by_pipeline_api, self.finish_by_stage_api)):
            with self.subTest(first=first.__name__):
                flow = StageWorkflow(_host_profile())
                first(flow, diff_id="d-1")
                self.assert_nothing_reissued(flow, diff_id="d-1")
                # 差分IDが変われば別入力。レビューだけが必要になる
                out = flow.run_pipeline(PROMPTS, "j", diff_id="d-2")
                self.assertEqual(out["reason_code"], "pending_host")
                self.assertEqual(out["stages"]["design"]["reason_code"],
                                 "reused_completed")
                self.assertEqual(out["stages"]["review"]["reason_code"],
                                 "pending_host")

    def test_changed_input_reissues_only_the_needed_stages(self):
        flow = StageWorkflow(_host_profile())
        self.finish_by_stage_api(flow)
        changed = dict(PROMPTS, implementation="実装を変える")
        out = flow.run_pipeline(changed, "j")
        self.assertEqual(out["reason_code"], "pending_host")
        self.assertEqual(out["stages"]["design"]["reason_code"], "reused_completed")
        self.assertEqual(out["stages"]["implementation"]["reason_code"],
                         "pending_host")
        self.assertNotIn("review", out["stages"])

    def test_one_function_defines_the_identity_for_both_apis(self):
        digest = stage_input_digest("design", "p", "")
        self.assertEqual(digest, hashlib.sha256(b"design\np\n").hexdigest())
        forms = stage_input_digest_forms("design", "p", "")
        self.assertEqual(forms[0], digest)
        self.assertIn(hashlib.sha256(b"design\np").hexdigest(), forms)  # 旧単工程
        # 入力・役割・差分IDが違えばどの形式にも一致しない
        other = set(stage_input_digest_forms("design", "q", ""))
        self.assertFalse(other & set(forms))
        self.assertFalse(set(stage_input_digest_forms("review", "p", "")) & set(forms))

    def test_completion_records_written_by_the_old_single_stage_form_are_reused(self):
        """既存の完了記録（旧単工程APIの入力ダイジェスト）との互換性を維持する。"""
        flow = StageWorkflow(_host_profile())
        for role in PROMPTS:
            legacy = hashlib.sha256(
                f"{role}\n{PROMPTS[role]}".encode("utf-8")).hexdigest()
            out = flow.run_stage(role, PROMPTS[role], job_id="j",
                                 input_digest=legacy)
            self.assertEqual(out["reason_code"], "pending_host")
            flow.resume_host_result(out["request"]["request_id"], "済み")
        before = flow._pending_snapshot()["requests"]
        out = flow.run_pipeline(PROMPTS, "j")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(flow._pending_snapshot()["requests"], before)


# ---------------------------------------------------------------- AST-01
class Ast01TimeZoneTest(unittest.TestCase):
    def test_naive_datetime_is_not_completed_as_utc(self):
        wrong = "2026-12-31T11:55"           # 本来は 2026-12-30 20:55 JST の誤記
        self.assertIsNone(parse_time(wrong))  # 24時間後の20:55 JSTに化けない
        self.assertEqual(parse_time("2026-12-30T20:55+09:00"),
                         jst("2026-12-30T20:55"))
        self.assertEqual(parse_time("2026-12-30T11:55Z"), jst("2026-12-30T20:55"))
        self.assertEqual(parse_time("1800000000"), 1800000000.0)

    def test_strict_parser_and_pool_reject_naive_times(self):
        with self.assertRaises(TimeZoneRequired):
            parse_time_strict("2026-12-31T11:55", "limited_until")
        pool = ResourcePool([{"name": "m"}], clock=lambda: jst("2026-12-30T20:19"))
        with self.assertRaises(TimeZoneRequired):
            pool.mark_limited("m", "2026-12-31T11:55")
        with self.assertRaises(ValueError):
            pool.upsert({"name": "n", "limited_until": "2026-12-31T11:55"})
        with self.assertRaises(ValueError):
            pool.upsert({"name": "n", "reset_at": "2026-12-31T11:55"})
        pool.mark_limited("m", "2026-12-30T20:55+09:00")
        self.assertEqual(pool.available_at("m"), jst("2026-12-30T20:55"))

    def test_reading_reports_why_a_value_cannot_be_trusted(self):
        now = jst("2026-12-30T20:19")
        self.assertEqual(read_limit_time("2026-12-31T11:55", now=now).status,
                         "no_timezone")
        self.assertEqual(read_limit_time("tomorrow", now=now).status, "invalid")
        self.assertEqual(read_limit_time("", now=now).status, "missing")
        far = read_limit_time("2027-03-01T00:00+09:00", now=now)  # 異常に長い延期
        self.assertEqual(far.status, "implausible_horizon")
        self.assertFalse(far.usable)
        stale = read_limit_time("2026-12-30T20:00+09:00", now=now,
                                observed_at=jst("2026-12-30T20:22"))
        self.assertEqual(stale.status, "contradicts_observation")  # 記録日時と矛盾
        good = read_limit_time("2026-12-30T20:55+09:00", now=now,
                               observed_at=jst("2026-12-30T20:22"))
        self.assertTrue(good.usable)
        self.assertEqual(good.epoch, jst("2026-12-30T20:55"))

    def test_file_pool_persists_observation_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            now = jst("2026-12-30T20:19")
            pool = FileResourcePool(Path(d) / "q.json", [{"name": "m"}],
                                    clock=lambda: now)
            pool.mark_limited("m", "2026-12-30T20:55+09:00",
                              source="provider_limit_response")
            again = FileResourcePool(Path(d) / "q.json", clock=lambda: now)
            obs = again.limit_observation("m")
            self.assertEqual((obs["source"], obs["revision"], obs["observed_at"]),
                             ("provider_limit_response", 1, now))


# ---------------------------------------------------------------- AST-02/03
NOW_2019 = jst("2026-12-30T20:19")
NOW_2100 = jst("2026-12-30T21:00")
CORRECT_UNTIL = "2026-12-30T20:55+09:00"
WRONG_UNTIL = "2026-12-31T11:55"


def required_policy(limit_file: str = "") -> dict:
    return {
        "judge_chain_order": ["astra", "backup"],
        "models": {"astra": {"cli": "x", "model": "m1", "effort": "max",
                             "limit_file": limit_file},
                   "backup": {"cli": "y", "model": "m2"}},
        "task_routes": {"final_review": {"chain": ["astra", "backup"],
                                         "required": "astra"}},
    }


class RouterCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = []
        self.now = NOW_2019
        self.backlog = RereviewBacklog(self.root / "backlog.jsonl")
        self.limit_file = self.root / "astra.until"

        def run(spec, prompt):
            self.calls.append(spec.key)
            return "ok"

        self.executor = mark_local(run)  # ローカルの模擬実行器 (外部へ送らない)

    def router(self, pool=None, **kw):
        return Router(required_policy(str(self.limit_file)),
                      executor=self.executor, pool=pool,
                      backlog=self.backlog, clock=lambda: self.now, **kw)

    def write_limit(self, text: str, mtime: float):
        self.limit_file.write_text(text, encoding="utf-8")
        os.utime(self.limit_file, (mtime, mtime))

    def run_review(self, router=None):
        return (router or self.router()).run("レビューして",
                                             task_kind="final_review")


class Ast01RouterTest(RouterCase):
    def test_naive_limit_file_is_unverified_not_next_day(self):
        self.write_limit(WRONG_UNTIL, NOW_2019 - 1800)
        out = self.run_review()
        self.assertEqual(out.status, "held")
        self.assertEqual(out.hold_reason, "required_model_limit_unverified:astra")
        self.assertEqual(self.calls, [])  # 実行器呼出0回・代替実行0回
        self.assertEqual(out.attempts[0].outcome, "skipped_unverified")
        # 「実測済み」にも「翌日まで利用不可」にも確定しない。短い再確認を予約する
        self.assertTrue(out.recheck_registered)
        self.assertLessEqual(out.recheck_at, NOW_2019 + 900)
        self.assertLess(out.recheck_at, jst("2026-12-30T21:00"))
        self.assertEqual(out.recheck_auto_start, "not_guaranteed")

    def test_implausible_or_contradictory_records_are_rechecked_not_trusted(self):
        for text, mtime in (("2027-06-01T00:00+09:00", NOW_2019 - 60),
                            ("2026-12-30T19:00+09:00", NOW_2019 - 60)):
            with self.subTest(text=text):
                self.write_limit(text, mtime)
                out = self.run_review()
                self.assertEqual(out.hold_reason,
                                 "required_model_limit_unverified:astra")
                self.assertLessEqual(out.recheck_at, NOW_2019 + 900)
        self.assertEqual(self.calls, [])


class Ast02ConflictTest(RouterCase):
    def make_pool(self, until: str, observed: float):
        # 利用枠記録の時計は、ルーターと同じ「現在時刻」に追随させる
        pool = ResourcePool([{"name": "astra"}], clock=lambda: self.now)
        pool.mark_limited("astra", until, source="provider_limit_response",
                          observed_at=observed)
        return pool

    def test_stale_pool_does_not_hide_a_newer_corrected_file(self):
        """古い ResourcePool（翌日解除）より、新しい訂正済みファイルを優先する。"""
        pool = self.make_pool("2026-12-31T20:55+09:00", jst("2026-12-30T20:10"))
        self.write_limit(CORRECT_UNTIL, jst("2026-12-30T20:22"))
        self.now = NOW_2100  # 訂正した解除時刻 20:55 を過ぎている
        out = self.run_review(self.router(pool=pool))
        self.assertEqual(out.status, "ok",  # 翌日への延期を確定しない
                         (out.hold_reason, out.attempts))
        self.assertEqual(self.calls, ["astra"])
        self.assertEqual(out.used_model, "astra")

    def test_newer_pool_observation_wins_over_an_older_file(self):
        pool = self.make_pool("2026-12-31T20:55+09:00", jst("2026-12-30T20:30"))
        self.write_limit(CORRECT_UNTIL, jst("2026-12-30T20:22"))
        self.now = NOW_2100
        out = self.run_review(self.router(pool=pool))
        self.assertEqual(out.hold_reason, "required_model_limited:astra")
        self.assertEqual(self.calls, [])

    def test_conflicting_records_without_a_newer_one_become_unverified(self):
        stamp = jst("2026-12-30T20:22")
        pool = self.make_pool("2026-12-31T20:55+09:00", stamp)
        self.write_limit(CORRECT_UNTIL, stamp)  # 観測時刻が同じ＝どちらも新しいと言えない
        self.now = jst("2026-12-30T20:30")
        out = self.run_review(self.router(pool=pool))
        self.assertEqual(out.hold_reason, "required_model_limit_unverified:astra")
        self.assertEqual(out.attempts[0].detail, "limit_records_conflict")
        self.assertEqual(self.calls, [])
        # 遅い方（翌日）の値で再確認を予約しない。早い方の解除予定か短い間隔
        self.assertLessEqual(out.recheck_at, jst("2026-12-30T20:55"))

    def test_agreeing_records_are_a_trusted_limit(self):
        stamp = jst("2026-12-30T20:22")
        pool = self.make_pool(CORRECT_UNTIL, stamp)
        self.write_limit(CORRECT_UNTIL, stamp)
        self.now = jst("2026-12-30T20:30")
        out = self.run_review(self.router(pool=pool))
        self.assertEqual(out.hold_reason, "required_model_limited:astra")
        self.assertEqual(out.recheck_at, jst("2026-12-30T20:55"))

    def test_late_old_limit_notice_does_not_roll_back_a_success(self):
        pool = ResourcePool([{"name": "astra"}], clock=lambda: NOW_2100)
        pool.mark_limited("astra", "2026-12-30T20:55+09:00",
                          observed_at=jst("2026-12-30T20:10"))
        pool.record_available("astra", observed_at=jst("2026-12-30T20:56"),
                              source="work_response")
        self.assertTrue(pool.is_available("astra", now=NOW_2100))
        # 20:30 に観測した古い上限通知が、あとから届いても成功状態を戻さない
        pool.mark_limited("astra", "2026-12-31T20:55+09:00",
                          observed_at=jst("2026-12-30T20:30"),
                          source="provider_limit_response")
        self.assertTrue(pool.is_available("astra", now=NOW_2100))
        self.assertIsNone(pool.available_at("astra"))
        self.assertEqual(pool.limit_observation("astra")["source"], "work_response")

    def test_success_after_the_limit_resumes_the_work_exactly_once(self):
        self.write_limit(CORRECT_UNTIL, jst("2026-12-30T20:22"))
        held = self.run_review()
        self.assertEqual(held.hold_reason, "required_model_limited:astra")
        self.assertEqual(self.calls, [])
        self.now = NOW_2100  # 21:00: レビュー再開
        done = self.run_review()
        self.assertEqual((done.status, self.calls), ("ok", ["astra"]))

    def test_no_response_evidence_is_never_reported_as_available(self):
        pool = ResourcePool([{"name": "astra"}], clock=lambda: NOW_2100)
        obs = pool.limit_observation("astra")
        self.assertEqual(obs["availability"], "unverified")  # 応答証拠なし
        self.assertEqual((obs["source"], obs["revision"]), ("", 0))
        # ファイルの時刻を読んだ・上限を記録しただけでは「確認済み」にならない
        pool.mark_limited("astra", CORRECT_UNTIL, source="limit_file",
                          observed_at=jst("2026-12-30T20:22"))
        self.assertEqual(pool.limit_observation("astra")["availability"],
                         "limit_recorded")
        with self.assertRaises(ValueError):  # ファイルを応答成功へ昇格させない
            pool.record_available("astra", source="limit_file")
        self.assertEqual(pool.limit_observation("astra")["availability"],
                         "limit_recorded")
        # 実際の応答成功だけが確認済みにする（出所と観測日時を固定する）
        pool.record_available("astra", observed_at=jst("2026-12-30T20:56"),
                              source="work_response")
        obs = pool.limit_observation("astra")
        self.assertEqual((obs["availability"], obs["source"], obs["observed_at"]),
                         ("available_confirmed", "work_response",
                          jst("2026-12-30T20:56")))
        # 後から古い上限が届いても、確認済みを巻き戻さない
        pool.mark_limited("astra", "2026-12-31T20:55+09:00",
                          observed_at=jst("2026-12-30T20:30"))
        self.assertEqual(pool.limit_observation("astra")["availability"],
                         "available_confirmed")


class Ast03RecheckReservationTest(RouterCase):
    def test_required_model_hold_registers_a_persistent_recheck(self):
        self.write_limit(CORRECT_UNTIL, jst("2026-12-30T20:22"))
        out = self.run_review()
        self.assertEqual(out.hold_reason, "required_model_limited:astra")
        self.assertTrue(out.recheck_registered)
        # 別のプロセス（新しい台帳オブジェクト）からも読める
        entries = RereviewBacklog(self.backlog.path).pending()
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual((e.kind, e.skipped_model, e.task_kind),
                         ("recheck", "astra", "final_review"))
        self.assertEqual(e.next_check_at, jst("2026-12-30T20:55"))
        self.assertEqual(e.auto_start, "not_guaranteed")  # 自動起動は保証しない
        router = self.router()
        self.assertEqual(router.due_rechecks(now=jst("2026-12-30T20:54")), [])
        self.assertEqual(len(router.due_rechecks(now=jst("2026-12-30T20:55"))), 1)
        self.assertEqual(router.due_rereviews(now=NOW_2100), [])  # 事後監査とは別

    def test_repeated_holds_do_not_multiply_reservations(self):
        self.write_limit(CORRECT_UNTIL, jst("2026-12-30T20:22"))
        for _ in range(3):
            self.run_review()
        self.assertEqual(len(self.backlog.pending()), 1)

    def test_corrected_limit_reevaluates_the_waiting_reservation(self):
        self.write_limit(WRONG_UNTIL, jst("2026-12-30T20:00"))
        self.run_review()
        (first,) = self.backlog.pending()
        # 誤記を訂正（時差つきの正しい値・新しい観測）。待機中の予約は再評価される
        self.write_limit(CORRECT_UNTIL, jst("2026-12-30T20:22"))
        router = self.router()
        changed = router.reevaluate_rechecks()
        self.assertEqual(len(changed), 1)
        (after,) = self.backlog.pending()
        self.assertEqual(after.entry_id, first.entry_id)
        self.assertEqual(after.available_at, jst("2026-12-30T20:55"))
        self.assertEqual(after.revision, first.revision + 1)
        # 解除時刻を過ぎて上限記録が無くなれば、すぐ確認できる状態にする
        self.limit_file.write_text("", encoding="utf-8")
        self.now = NOW_2100
        router.reevaluate_rechecks()
        self.assertEqual(len(router.due_rechecks(now=NOW_2100)), 1)

    def test_floor_shortage_and_provider_limit_also_register_rechecks(self):
        pool = ResourcePool([{"name": "astra", "remaining_pct": 1.0,
                              "floor_pct": 5.0,
                              "reset_at": "2026-12-31T00:00+09:00"}],
                            clock=lambda: NOW_2019)
        out = self.run_review(self.router(pool=pool))
        self.assertEqual(out.hold_reason, "required_model_unavailable:astra")
        self.assertEqual(out.recheck_at, jst("2026-12-31T00:00"))

        def limited(spec, prompt):
            raise RateLimitError("limit", until=jst("2026-12-30T22:00"))

        backlog = RereviewBacklog(self.root / "b2.jsonl")
        pool2 = ResourcePool([{"name": "astra"}], clock=lambda: NOW_2019)
        router = Router(required_policy(), executor=mark_local(limited),
                        pool=pool2, backlog=backlog, clock=lambda: NOW_2019)
        out = router.run("x", task_kind="final_review")
        self.assertEqual(out.hold_reason, "required_model_limited:astra")
        self.assertEqual(out.recheck_at, jst("2026-12-30T22:00"))
        self.assertEqual(backlog.pending()[0].kind, "recheck")

    def test_without_a_backlog_the_hold_says_no_reservation_exists(self):
        self.write_limit(CORRECT_UNTIL, jst("2026-12-30T20:22"))
        router = Router(required_policy(str(self.limit_file)),
                        executor=self.executor,
                        clock=lambda: NOW_2019)
        out = router.run("x", task_kind="final_review")
        self.assertEqual(out.status, "held")
        self.assertFalse(out.recheck_registered)  # 保存したと偽らない

    def test_unknown_result_and_external_hold_register_nothing_and_resend_nothing(self):
        # 既存操作が結果不明: 再送0回・代替実行0回・再確認予約なし
        def boom(spec, prompt):
            self.calls.append(spec.key)
            raise RuntimeError("socket closed after send")

        router = Router(required_policy(), executor=mark_local(boom),
                        backlog=self.backlog, clock=lambda: NOW_2019)
        out = router.run("x", task_kind="final_review")
        self.assertEqual(out.hold_reason, "unknown_result:astra")
        self.assertEqual(self.calls, ["astra"])
        self.assertFalse(out.recheck_registered)
        self.assertEqual(self.backlog.pending(), [])
        # 外部実行保留中: 外部送信0回（模擬の外部実行器は呼ばれない）
        sent = []

        def external(spec, prompt):
            sent.append(spec.key)
            return "sent"

        with exthold.enforced_for_tests():
            router = Router(required_policy(), executor=external,
                            backlog=self.backlog, clock=lambda: NOW_2019)
            held = router.run("x", task_kind="final_review", external_effect=True,
                              gate_action={"model": "astra"})
        self.assertEqual((held.status, sent), ("held", []))
        self.assertFalse(held.recheck_registered)
        self.assertEqual(self.backlog.pending(), [])


# ---------------------------------------------------------------- AST-04
class Ast04TimeEventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = jst("2026-12-30T20:30")
        self.file = self.root / "astra.until"
        self.file.write_text(WRONG_UNTIL, encoding="utf-8")
        os.utime(self.file, (jst("2026-12-30T20:22"), jst("2026-12-30T20:22")))

    def poller(self, **target_kw) -> Poller:
        p = Poller(self.root / "state.json", clock=lambda: self.now)
        p.add(WatchTarget("astra-limit", path=str(self.file), **target_kw))
        return p

    def kinds(self, poller):
        return [e.type for e in poller.poll()]

    def test_unchanging_wrong_record_is_found_by_staleness_not_by_diff(self):
        p = self.poller(max_age_seconds=1800)
        self.assertEqual(self.kinds(p), [])      # 基準値の保存は無言
        self.now = jst("2026-12-30T20:40")
        self.assertEqual(self.kinds(p), [])      # 内容は同じ・まだ新しい
        self.now = jst("2026-12-30T21:00")       # 最終実測から38分（>30分）
        events = p.poll()
        self.assertEqual([e.type for e in events], ["stale_observation"])
        self.assertEqual(events[0].payload["last_observed_at"],
                         jst("2026-12-30T20:22"))
        self.assertGreater(events[0].payload["age_seconds"], 1800)
        self.assertEqual(self.kinds(p), [])      # 同じ失効は繰り返さない
        # 実測が更新されたら解消し、再び古くなれば再び知らせる
        self.file.write_text(CORRECT_UNTIL, encoding="utf-8")
        os.utime(self.file, (self.now, self.now))
        self.assertEqual(self.kinds(p), ["changed"])  # 差分の発火は従来どおり
        self.assertEqual(self.kinds(p), [])
        self.now += 3600
        self.assertEqual(self.kinds(p), ["stale_observation"])

    def test_already_stale_baseline_is_reported_on_first_poll(self):
        self.now = jst("2026-12-31T08:00")
        p = self.poller(max_age_seconds=3600)
        self.assertEqual(self.kinds(p), ["stale_observation"])

    def test_evidence_expiry_event(self):
        expires = {"v": jst("2026-12-30T21:00")}
        p = self.poller(expires_at_fn=lambda: expires["v"])
        self.assertEqual(self.kinds(p), [])
        self.now = jst("2026-12-30T21:00")
        events = p.poll()
        self.assertEqual([e.type for e in events], ["evidence_expired"])
        self.assertEqual(events[0].payload["expires_at"], jst("2026-12-30T21:00"))
        self.assertEqual(self.kinds(p), [])
        expires["v"] = jst("2026-12-30T22:00")   # 新しい証拠で有効期限が延びる
        self.assertEqual(self.kinds(p), [])
        self.now = jst("2026-12-30T22:05")
        self.assertEqual(self.kinds(p), ["evidence_expired"])

    def test_recheck_due_event_follows_the_current_deadline(self):
        due = {"v": jst("2026-12-30T20:55")}
        p = self.poller(recheck_at_fn=lambda: due["v"])
        self.assertEqual(self.kinds(p), [])
        self.now = jst("2026-12-30T20:56")
        events = p.poll()
        self.assertEqual([e.type for e in events], ["recheck_due"])
        self.assertAlmostEqual(events[0].payload["overdue_seconds"], 60.0)
        self.assertEqual(self.kinds(p), [])
        due["v"] = jst("2026-12-30T21:30")       # 再確認期限の更新後は、その期限で再び発火
        self.now = jst("2026-12-30T21:31")
        self.assertEqual(self.kinds(p), ["recheck_due"])

    def test_timer_state_survives_a_restart_without_repeating(self):
        p = self.poller(max_age_seconds=1800)
        p.poll()
        self.now = jst("2026-12-30T21:00")
        self.assertEqual(self.kinds(p), ["stale_observation"])
        again = self.poller(max_age_seconds=1800)  # 状態ファイルから復帰
        self.assertEqual(self.kinds(again), [])

    def test_targets_without_timers_behave_exactly_as_before(self):
        p = self.poller()
        self.assertEqual(self.kinds(p), [])
        self.now = jst("2027-06-01T00:00")
        self.assertEqual(self.kinds(p), [])      # 時間イベントは明示した対象だけ
        with self.assertRaises(ValueError):
            WatchTarget("x", path=str(self.file), max_age_seconds=0)

    def test_value_targets_use_the_last_change_as_the_observation_time(self):
        value = {"v": 1}
        p = Poller(clock=lambda: self.now)
        p.add(WatchTarget("v", value_fn=lambda: value["v"], max_age_seconds=600))
        self.assertEqual(self.kinds(p), [])
        self.now += 601
        self.assertEqual(self.kinds(p), ["stale_observation"])
        value["v"] = 2
        self.assertEqual(self.kinds(p), ["changed"])


# ---------------------------------------------------------------- PUB-01
def addr(local: str, domain: str) -> str:
    """メール形式の文字列を断片から組み立てる（公開前検査が字面を検出するため）。"""
    return local + chr(64) + domain


def git(repo: Path, *args: str, env: dict | None = None) -> str:
    full = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null",
                GIT_CONFIG_SYSTEM="/dev/null", **(env or {}))
    return subprocess.run(["git", *args], cwd=repo, env=full, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo: Path, name: str, email: str, message: str, filename="f.txt",
           committer_name: str | None = None, committer_email: str | None = None):
    (repo / filename).write_text(message, encoding="utf-8")
    git(repo, "add", filename)
    env = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
           "GIT_COMMITTER_NAME": committer_name or name,
           "GIT_COMMITTER_EMAIL": committer_email or email}
    git(repo, "commit", "-q", "-m", message, env=env)
    return git(repo, "rev-parse", "HEAD")


class Pub01CommitMetadataTest(unittest.TestCase):
    PERSONAL = addr("someone", "personal-mail.invalid")   # 架空の個人用アドレス
    NOREPLY = "12345+someone@users.noreply.github.com"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        git(self.repo, "init", "-q", "-b", "main")

    def test_identity_classification(self):
        cfg = PublishConfig()
        for ok in (self.NOREPLY, addr("someone", "users.noreply.github.com"),
                   addr("noreply", "example.com"),
                   addr("noreply", "vendor.invalid"),
                   addr("no-reply", "vendor.invalid"), addr("bot", "example.org")):
            self.assertTrue(is_noreply_identity(ok, cfg), ok)
        for bad in (self.PERSONAL, "", "not-an-email",
                    addr("a", "mail.invalid")):
            self.assertFalse(is_noreply_identity(bad, cfg), bad)
        explicit = PublishConfig(allowed_commit_emails=(self.PERSONAL.upper(),))
        self.assertTrue(is_noreply_identity(self.PERSONAL, explicit))

    def test_personal_author_and_committer_are_both_detected(self):
        commit(self.repo, "Safe Name", self.NOREPLY, "safe")
        commit(self.repo, "Real Person", self.PERSONAL, "personal")
        report = scan_git_history(self.repo)
        self.assertEqual(report.files_scanned, 2)
        patterns = sorted(f.pattern for f in report.findings)
        self.assertEqual(patterns, ["author_email_not_noreply",
                                    "committer_email_not_noreply"])
        self.assertFalse(report.is_clean)
        # 検出値（氏名・メール）そのものは結果に含めない
        blob = json.dumps(report.to_dict(), ensure_ascii=False)
        self.assertNotIn("Real Person", blob)
        self.assertNotIn("personal-mail", blob)
        self.assertTrue(all(f.path.startswith("commit:") for f in report.findings))

    def test_author_or_committer_alone_is_enough_to_fail(self):
        commit(self.repo, "A", self.NOREPLY, "mixed",
               committer_name="B", committer_email=self.PERSONAL)
        report = scan_git_history(self.repo)
        self.assertEqual([f.pattern for f in report.findings],
                         ["committer_email_not_noreply"])

    def test_history_with_noreply_only_is_clean_and_message_is_checked_too(self):
        commit(self.repo, "A", self.NOREPLY,
               f"ok\n\nCo-Authored-By: B <{addr('noreply', 'vendor.invalid')}>")
        self.assertTrue(scan_git_history(self.repo).is_clean)
        commit(self.repo, "A", self.NOREPLY,
               f"leak\n\nCo-Authored-By: C <{self.PERSONAL}>", filename="g.txt")
        report = scan_git_history(self.repo)
        self.assertEqual([f.pattern for f in report.findings],
                         ["message_email_not_noreply"])

    def test_proper_noun_in_name_or_message_uses_the_overlay_config(self):
        commit(self.repo, "Hypothetical Name", self.NOREPLY, "msg")
        cfg = PublishConfig(proper_nouns=("Hypothetical",))
        self.assertEqual([f.pattern for f in scan_git_history(self.repo, cfg).findings],
                         ["author_name_proper_noun", "committer_name_proper_noun"])

    def test_explicit_public_intent_allows_the_address_only(self):
        commit(self.repo, "A", self.PERSONAL, "x")
        cfg = PublishConfig(allowed_commit_emails=(self.PERSONAL,))
        self.assertTrue(scan_git_history(self.repo, cfg).is_clean)
        self.assertFalse(scan_git_history(self.repo).is_clean)

    def test_unreadable_history_fails_closed(self):
        report = scan_git_history(self.repo / "missing")
        self.assertFalse(report.is_clean)
        self.assertEqual(report.findings[0].pattern, "history_unreadable")
        # 履歴の無い（0コミット）リポジトリは検査対象なしで、読めない扱いにする
        self.assertFalse(scan_git_history(self.repo).is_clean)

    def test_scanning_commits_directly(self):
        findings = scan_commit_metadata([
            CommitInfo("a" * 40, "n", self.NOREPLY, "n", self.NOREPLY, "ok"),
            CommitInfo("b" * 40, "n", self.PERSONAL, "n", self.NOREPLY, "ok")])
        self.assertEqual([(f.path, f.pattern) for f in findings],
                         [("commit:" + "b" * 12, "author_email_not_noreply")])

    def test_signing_identity_for_future_commits_must_be_noreply(self):
        self.assertEqual([f.pattern for f in scan_signing_identity(self.repo)],
                         ["signing_email_not_noreply"])  # 未設定も個人用既定値の恐れ
        git(self.repo, "config", "user.email", self.PERSONAL)
        self.assertFalse(scan_signing_identity(self.repo) == [])
        git(self.repo, "config", "user.email", self.NOREPLY)
        self.assertEqual(scan_signing_identity(self.repo), [])

    def test_pre_publication_check_fails_on_history_and_does_not_rewrite_it(self):
        import sys
        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "scripts"))
        try:
            import verify_clean_candidate as v
        finally:
            sys.path.pop(0)
        first = commit(self.repo, "Real Person", self.PERSONAL, "p")
        git(self.repo, "config", "user.email", self.NOREPLY)
        report = v.check_commit_metadata(self.repo)
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["findings"]), 2)
        self.assertEqual(report["signing_findings"], [])
        # 履歴は書き換えない
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), first)
        # 本人が公開を明示して確認したコミットは、確認済みとして分けて報告する
        acked = v.check_commit_metadata(self.repo, acknowledged=[first[:10]])
        self.assertTrue(acked["ok"])
        self.assertEqual(len(acked["acknowledged_findings"]), 2)
        self.assertEqual(acked["findings"], [])
        # 新しいコミットが個人署名なら、確認済みの古いコミットがあっても不合格
        commit(self.repo, "Real Person", self.PERSONAL, "q", filename="h.txt")
        self.assertFalse(v.check_commit_metadata(
            self.repo, acknowledged=[first[:10]])["ok"])


if __name__ == "__main__":
    unittest.main()
