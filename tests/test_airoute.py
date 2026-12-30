"""T5 AIR-01〜03 テスト。実外部AI呼び出し・課金・外部送信は一切しない (全てモック)。"""
import tempfile
import unittest
from pathlib import Path

from agent_large.airoute.adapters import NotSent
from agent_large.airoute.execgate import mark_local
from agent_large.airoute import (
    DialogueEngine, Participant, RateLimitError, RereviewBacklog, ResourcePool,
    Router, TranscriptStore, default_policy, default_policy_dict, load_policy,
    parse_time, verify_model_ids,
)

NOW = 1_800_000_000.0


def mock_executor(answers=None, limits=None, calls=None):
    answers = answers or {}
    limits = limits or {}

    def run(spec, prompt):
        if calls is not None:
            calls.append((spec.key, spec.effort, prompt))
        if spec.key in limits:
            raise RateLimitError("上限到達 (モック)", until=limits[spec.key])
        return answers.get(spec.key, f"{spec.key} の回答")

    return mark_local(run)  # ローカルの模擬実行器 (外部へ送らない)


class ConfigTest(unittest.TestCase):
    def test_default_chain_tier1_tier2_tier3(self):
        policy = default_policy()
        self.assertEqual(policy.judge_chain_order, ("tier1", "tier2", "tier3"))
        self.assertEqual(policy.chain_for("operational_judgment"),
                         ("tier1", "tier2", "tier3"))

    def test_yaml_string_config_changes_model_and_effort(self):
        policy = load_policy("""
version: 3
judge_chain_order: [tier3, tier1]
models:
  tier1: {cli: codex, model: m1, effort: medium}
  tier3: {cli: claude, model: m2, effort: low}
""")
        self.assertEqual(policy.judge_chain_order, ("tier3", "tier1"))
        self.assertEqual(policy.models["tier1"].effort, "medium")

    def test_yaml_file_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "routing-policy.yaml"
            p.write_text("judge_chain_order: [a]\nmodels:\n  a: {model: x}\n",
                         encoding="utf-8")
            self.assertEqual(load_policy(p).judge_chain_order, ("a",))

    def test_unknown_reference_rejected(self):
        bad = default_policy_dict()
        bad["judge_chain_order"] = ["tier1", "ghost"]
        with self.assertRaises(ValueError):
            load_policy(bad)

    def test_unknown_effort_rejected(self):
        bad = default_policy_dict()
        bad["models"]["tier1"]["effort"] = "turbo"
        with self.assertRaises(ValueError):
            load_policy(bad)

    def test_duplicate_chain_rejected(self):
        bad = default_policy_dict()
        bad["judge_chain_order"] = ["tier1", "tier1"]
        with self.assertRaises(ValueError):
            load_policy(bad)

    def test_verify_model_ids_tier3_k(self):
        policy = default_policy()
        catalog = {"codex": ["tier1"], "agy": ["tier2"], "claude": ["tier3"]}
        problems = verify_model_ids(policy, catalog)
        # sonnet / tier4 はカタログ未掲載として検出される
        self.assertEqual({p["model_key"] for p in problems}, {"sonnet", "tier4"})
        self.assertTrue(all(p["fix"] == "config_only" for p in problems
                            if p["problem"] == "model_id_not_found"))


class RouterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = TranscriptStore(root / "transcripts", trusted_root=root)
        self.backlog = RereviewBacklog(root / "backlog.jsonl")
        # 安全側の期待値更新 (P0-04): 未登録資源は既定で拒否するため、
        # 試験で使うモデル枠を明示登録する。
        self.pool = ResourcePool(
            [{"name": k} for k in ("tier1", "tier2", "tier3", "a", "b")],
            clock=lambda: NOW)

    def tearDown(self):
        self.tmp.cleanup()

    def router(self, executor, policy=None):
        return Router(policy or default_policy(), executor=executor,
                      pool=self.pool, transcript_store=self.store,
                      backlog=self.backlog, clock=lambda: NOW)

    def test_primary_success_no_backlog(self):
        out = self.router(mock_executor()).run("判定して")
        self.assertTrue(out.ok)
        self.assertEqual(out.used_model, "tier1")
        self.assertEqual(out.backlog_entry_ids, [])
        self.assertEqual(self.backlog.pending(), [])

    def test_rate_limit_falls_back_immediately_and_backlogs(self):
        calls = []
        out = self.router(mock_executor(limits={"tier1": NOW + 3600},
                                        calls=calls)).run("判定して")
        self.assertTrue(out.ok)
        self.assertEqual(out.used_model, "tier2")
        self.assertEqual([c[0] for c in calls], ["tier1", "tier2"])
        pending = self.backlog.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].skipped_model, "tier1")
        self.assertEqual(pending[0].used_model, "tier2")
        self.assertEqual(pending[0].available_at, NOW + 3600)
        # 上限はプールにも記録され、解除前は再審対象にならない
        self.assertFalse(self.pool.is_available("tier1", now=NOW))
        self.assertEqual(self.router(mock_executor()).due_rereviews(now=NOW), [])
        self.assertEqual(len(self.router(mock_executor())
                             .due_rereviews(now=NOW + 3601)), 1)

    def test_known_limit_skips_without_calling(self):
        self.pool.upsert({"name": "tier1", "limited_until": NOW + 600})
        self.pool.upsert({"name": "tier2", "limited_until": NOW + 600})
        calls = []
        out = self.router(mock_executor(calls=calls)).run("判定して")
        self.assertEqual(out.used_model, "tier3")
        self.assertEqual([c[0] for c in calls], ["tier3"])  # 上限中は呼ばない
        self.assertEqual({e.skipped_model for e in self.backlog.pending()},
                         {"tier1", "tier2"})

    def test_all_limited_fails_without_answer(self):
        out = self.router(mock_executor(
            limits={"tier1": NOW + 1, "tier2": NOW + 1, "tier3": NOW + 1})).run("x")
        self.assertEqual(out.status, "failed")
        self.assertEqual(out.answer, "")

    def test_crossing_requires_top_model_no_silent_fallback(self):
        out = self.router(mock_executor(limits={"tier1": NOW + 600})).run(
            "越境前審査", task_kind="crossing_pre_review", crossing=True)
        self.assertEqual(out.status, "held")
        self.assertIn("tier1", out.hold_reason)
        self.assertEqual(out.used_model, "")

    def test_not_sent_error_falls_back(self):
        # 未送信が確実な失敗 (NotSent) だけ次段へ代替してよい
        def flaky(spec, prompt):
            if spec.key == "tier1":
                raise NotSent("preflight_failed")
            return "代替回答"
        out = self.router(mark_local(flaky)).run("x")
        self.assertTrue(out.ok)
        self.assertEqual(out.used_model, "tier2")
        self.assertEqual(out.attempts[0].outcome, "error")

    def test_generic_exception_is_unknown_and_never_falls_back(self):
        # Astra P0-04: 汎用例外は送信後かもしれない。再送・代替しない。
        for exc in (RuntimeError("secret-token-123"), ValueError("x")):
            calls = []

            def flaky(spec, prompt, exc=exc, calls=calls):
                calls.append(spec.key)
                raise exc
            out = self.router(mark_local(flaky)).run("x")
            self.assertEqual(out.status, "held")
            self.assertIn("unknown_result", out.hold_reason)
            self.assertEqual(calls, ["tier1"])  # 次段 (tier2) は呼ばない
            # 例外の文字列は保存しない (型名だけ)
            self.assertNotIn("secret-token-123", repr(out.attempts))
            self.assertNotIn("secret-token-123", out.hold_reason)

    def test_transcript_verbatim_and_hash(self):
        prompt = "原文プロンプト\n改行と  空白を保持"
        out = self.router(mock_executor(answers={"tier1": "回答\n全文"})).run(prompt)
        rec = out.transcript
        self.assertIsNotNone(rec)
        self.assertEqual(Path(rec.prompt_path).read_text(encoding="utf-8"), prompt)
        self.assertEqual(Path(rec.answer_path).read_text(encoding="utf-8"), "回答\n全文")
        self.assertTrue(rec.verify_files())
        # 改竄すると検証が落ちる
        Path(rec.answer_path).write_text("書き換え", encoding="utf-8")
        self.assertFalse(rec.verify_files())

    def test_hot_reload_changes_order_and_effort(self):
        calls = []
        router = self.router(mock_executor(calls=calls))
        router.apply_overrides({
            "judge_chain_order": ["tier3", "tier1"],
            "models": {"tier3": {"effort": "medium"}},
            "task_routes": {"operational_judgment": {"chain": ["tier3", "tier1"]}},
        })
        out = router.run("x")
        self.assertEqual(out.used_model, "tier3")
        self.assertEqual(out.effort, "medium")
        self.assertEqual(calls[0][1], "medium")

    def test_task_route_primary_fallback(self):
        out = self.router(mock_executor(limits={"sonnet": NOW + 60})).run(
            "実装", task_kind="standard_coding_tests")
        self.assertEqual(out.used_model, "tier3")

    def test_backlog_mark_done(self):
        self.router(mock_executor(limits={"tier1": NOW + 60})).run("x")
        entry = self.backlog.pending()[0]
        self.assertTrue(self.backlog.mark_done(entry.entry_id, note="再審済み"))
        self.assertEqual(self.backlog.pending(), [])
        self.assertFalse(self.backlog.mark_done(entry.entry_id))

    def test_floor_blocks_and_falls_back(self):
        self.pool.upsert({"name": "tier2", "remaining_pct": 32,
                          "floor_pct": 30, "emergency_floor_pct": 10})
        out = self.router(mock_executor(limits={"tier1": NOW + 60})).run(
            "x", cost_pct=5)
        # tier2 は 32-5=27 < フロア30 で飛ばし tier3 へ
        self.assertEqual(out.used_model, "tier3")
        self.assertIn("below_floor", [a.outcome for a in out.attempts])


class ResourcePoolTest(unittest.TestCase):
    def setUp(self):
        self.pool = ResourcePool(clock=lambda: NOW)

    def test_floor_and_emergency_floor(self):
        self.pool.upsert({"name": "tier2", "remaining_pct": 32,
                          "floor_pct": 30, "emergency_floor_pct": 10})
        self.assertFalse(self.pool.can_use("tier2", cost_pct=5).allowed)
        self.assertTrue(self.pool.can_use("tier2", cost_pct=5,
                                          emergency=True).allowed)
        self.assertTrue(self.pool.can_use("tier2", cost_pct=1).allowed)

    def test_consume_only_when_allowed(self):
        self.pool.upsert({"name": "a", "remaining_pct": 50, "floor_pct": 45})
        self.assertFalse(self.pool.consume("a", cost_pct=10).allowed)
        self.assertEqual(self.pool.get("a").remaining_pct, 50)  # 拒否時は不変
        self.assertTrue(self.pool.consume("a", cost_pct=4).allowed)
        self.assertEqual(self.pool.get("a").remaining_pct, 46)

    def test_locked_resource_never_consumed(self):
        self.pool.upsert({"name": "reserved", "remaining_pct": 90, "locked": True})
        decision = self.pool.consume("reserved", cost_pct=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.alternative, "user_confirmation_required")

    def test_expiry_plan_48h_meaningful_tasks_only(self):
        self.pool.upsert({"name": "pair", "remaining_pct": 80,
                          "expires_at": NOW + 24 * 3600})
        self.pool.upsert({"name": "far", "remaining_pct": 80,
                          "expires_at": NOW + 200 * 3600})
        plan = self.pool.plan_expiry_use([
            {"name": "大規模監査", "cost_pct": 50, "value": 10},
            {"name": "空回し消化", "cost_pct": 10, "value": 0},
            {"name": "棚卸し", "cost_pct": 40, "value": 5},
        ], hours=48, now=NOW)
        self.assertEqual([i.task for i in plan.items], ["大規模監査"])
        self.assertFalse(plan.billing_executed)

    def test_expiry_plan_reports_unused_honestly(self):
        self.pool.upsert({"name": "pair", "remaining_pct": 80,
                          "expires_at": NOW + 3600})
        plan = self.pool.plan_expiry_use([], now=NOW)
        self.assertEqual(plan.items, [])
        self.assertEqual(plan.unused[0]["reason"], "no_meaningful_task")

    def test_investment_proposal_never_bills(self):
        card = self.pool.investment_proposal(
            bottleneck="枠不足", added_cost="月額X", expected_return="短縮",
            free_alternatives=["形状分散"])
        self.assertTrue(card["requires_user"])
        self.assertFalse(card["billing_executed"])

    def test_snapshot_and_parse_time(self):
        self.pool.upsert({"name": "a", "remaining_pct": 10,
                          "reset_at": "2030-01-01T00:00:00+00:00"})
        snap = self.pool.snapshot(now=NOW)[0]
        self.assertEqual(snap["remaining_pct"], 10)
        self.assertIsNotNone(snap["hours_to_expiry"])
        self.assertEqual(parse_time("1800000000"), NOW)
        self.assertIsNone(parse_time("not-a-time"))


class DialogueTest(unittest.TestCase):
    def test_dialogue_full_transcript_and_summary(self):
        prompts = []

        def executor(participant, prompt):
            prompts.append(prompt)
            if participant.role == "critic":
                return "批判: 前提が未検証\n批判: 停止条件がない"
            return "修正: 前提を検証済みに変更\n修正: 停止条件を追加"

        with tempfile.TemporaryDirectory() as d:
            engine = DialogueEngine(mark_local(executor), log_dir=d, log_trusted_root=d, clock=lambda: NOW)
            result = engine.run("大規模設計", [
                Participant("設計役", "tier2", "designer"),
                Participant("批評役", "tier1", "critic"),
            ], rounds=2, constraints="縮小しない")
            self.assertEqual(len(result.utterances), 4)
            log = Path(result.log_path).read_text(encoding="utf-8")
            # 全員の発言全文が保存される (要約で置き換えない)
            self.assertIn("批判: 前提が未検証", log)
            self.assertIn("修正: 停止条件を追加", log)
            self.assertIn("設計役", result.summary)
            self.assertIn("批評役", result.summary)
            self.assertTrue(result.log_sha256)
            # 後続プロンプトに過去発言全文が入る
            self.assertIn("これまでの発言", prompts[-1])

    def test_dialogue_validation(self):
        engine = DialogueEngine(mark_local(lambda p, prompt: "x"))
        with self.assertRaises(ValueError):
            engine.run("t", [Participant("一人", "a", "designer")])
        with self.assertRaises(ValueError):
            engine.run("t", [Participant("A", "a", "designer"),
                             Participant("A", "b", "critic")])
        with self.assertRaises(ValueError):
            Participant("X", "a", "judge")


if __name__ == "__main__":
    unittest.main()
