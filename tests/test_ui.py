"""UIX-01 テスト: 一覧画面データ・ダイジェスト・HTML・通知振り分け・略称解説。"""
import unittest

from agent_large.ui import (
    ApprovalCard, NightResult, Notification, PrivacyViolation, TaskItem,
    annotate, build_dashboard, build_digest, find_unexplained_codes,
    render_html, route_notifications,
)
from agent_large.ui.dashboard import DOMAIN_IDS


def sample_dashboard():
    return build_dashboard(
        tasks=[
            TaskItem("t1", "research", "提出候補の検証", "done"),
            TaskItem("t2", "research", "探索ループ", "running"),
            TaskItem("t3", "study", "第3章", "ready"),
            TaskItem("t4", "routine", "週次評価", "blocked-gate"),
            TaskItem("t5", "unknown-x", "分野不明", "ready"),
        ],
        approvals=[
            ApprovalCard("a1", "research", "提出してよいか", {"ref": "cand-1"}, "枠消費"),
            ApprovalCard("a2", "dev", "公開してよいか", {"repo": "x"}),
        ],
        # 成果として数えるには、検証済みの出所・対象版・検証日時・対象時間帯が必要 (CL-04)
        night_results=[NightResult(
            "research", "夜間探索完了", "候補1件", 3,
            verified_at="2026-12-30T03:00:00+09:00", outcome_id="out-1",
            reference="artifacts/out-1.json", input_version="v1",
            window_start="2026-12-29T22:00:00+09:00",
            window_end="2026-12-30T06:00:00+09:00")],
        running_loops=[{"loop_id": "L1", "domain": "research", "title": "探索", "state": "running"}],
        disabled_domains=["routine"],
        kpis={"study": {"進捗": "3章/21章"}},
    )


class DashboardTest(unittest.TestCase):
    def test_seven_tabs_always(self):
        d = build_dashboard()
        self.assertEqual([t["domain"] for t in d["tabs"]], list(DOMAIN_IDS))
        self.assertEqual(len(d["tabs"]), 7)

    def test_scope_local_only(self):
        self.assertEqual(sample_dashboard()["scope"], "local_or_private_only")

    def test_counts_and_unknown(self):
        d = sample_dashboard()
        self.assertEqual(d["overview"]["task_total"], 5)  # 未知分野も総数に含む
        self.assertEqual(d["overview"]["unknown_domain_task_count"], 1)
        self.assertEqual(d["overview"]["counts"]["done"], 1)
        self.assertEqual(d["overview"]["counts"]["blocked-gate"], 1)

    def test_approvals_aggregated_and_per_tab(self):
        d = sample_dashboard()
        self.assertEqual(d["overview"]["approval_count"], 2)
        research = next(t for t in d["tabs"] if t["domain"] == "research")
        self.assertEqual(len(research["approvals"]), 1)

    def test_disabled_domain_flagged(self):
        d = sample_dashboard()
        self.assertEqual(d["overview"]["disabled_domains"][0]["domain"], "routine")
        routine = next(t for t in d["tabs"] if t["domain"] == "routine")
        self.assertTrue(routine["disabled"])

    def test_night_and_loops(self):
        d = sample_dashboard()
        self.assertEqual(d["overview"]["night_result_count"], 1)
        self.assertEqual(d["overview"]["running_loop_count"], 1)

    def test_approval_payload_binding(self):
        card = ApprovalCard("a", "research", "t", {"x": 1})
        self.assertTrue(card.verify(card.payload_sha))
        self.assertFalse(card.verify("0" * 64))
        self.assertFalse(card.verify(""))
        # ペイロードが変わればSHAも変わる（表示と別内容の承認を防ぐ）
        other = ApprovalCard("a", "research", "t", {"x": 2})
        self.assertNotEqual(card.payload_sha, other.payload_sha)
        self.assertEqual(card.to_dict()["action"]["mode"], "display_only")


class DigestTest(unittest.TestCase):
    def test_morning_structure(self):
        text = build_digest(sample_dashboard(), "morning", "12/30")
        for needle in ("件名: 朝まとめ", "結論:", "夜間の成果: 1件", "分野別の状況:",
                       "数値:", "要判断（1か所集約）", "⏭️ 次工程:"):
            self.assertIn(needle, text)

    def test_disabled_at_conclusion(self):
        text = build_digest(sample_dashboard(), "morning")
        self.assertIn("日常 が停止中", text)

    def test_evening(self):
        text = build_digest(build_dashboard(), "evening")
        self.assertIn("件名: 就寝前まとめ", text)
        self.assertIn("待機中", text)
        self.assertIn("本日の成果: 未測定", text)

    def test_bad_kind(self):
        with self.assertRaises(ValueError):
            build_digest(build_dashboard(), "noon")

    def test_glossary_annotated_every_time(self):
        d = build_dashboard(tasks=[TaskItem("t", "research", "E6とE6の比較", "ready")])
        text = build_digest(d, "morning", glossary={"E6": "待機抑制の修正"})
        # ダイジェスト本文にタスク名は出ないので annotate 直接でも確認
        self.assertEqual(annotate("E6とE6", {"E6": "待機抑制の修正"}).count("（待機抑制の修正）"), 2)
        self.assertNotIn("解説未登録", text)

    def test_unexplained_code_warned(self):
        d = build_dashboard(kpis={"research": {"方式": "H02採用"}})
        text = build_digest(d, "morning")
        self.assertIn("解説未登録の略称: H02", text)

    def test_next_steps(self):
        text = build_digest(build_dashboard(), "morning", next_steps=["✅着手済み: 探索開始"])
        self.assertIn("✅着手済み: 探索開始", text)


class GlossaryTest(unittest.TestCase):
    def test_default_glossary(self):
        self.assertIn("KPI（重要指標）", annotate("KPIを見る"))

    def test_no_double_annotate(self):
        self.assertEqual(annotate("KPI（重要指標）を見る"), "KPI（重要指標）を見る")

    def test_find_unexplained(self):
        self.assertEqual(find_unexplained_codes("E6とH02とE6"), ["E6", "H02"])
        self.assertEqual(find_unexplained_codes("E6（説明）", {}), [])
        self.assertEqual(find_unexplained_codes("E6", {"E6": "x"}), [])


class RenderTest(unittest.TestCase):
    def test_self_contained_no_external(self):
        out = render_html(sample_dashboard())
        for bad in ("http://", "https://", "<script", "<form", "src=", "href="):
            self.assertNotIn(bad, out)
        self.assertIn("ローカル／private限定", out)

    def test_approval_button_display_only_with_binding(self):
        out = render_html(sample_dashboard())
        self.assertIn("disabled", out)
        self.assertIn("data-payload-sha=", out)
        self.assertIn("承認（表示のみ）", out)
        self.assertIn("全停止スイッチ（表示のみ）", out)

    def test_escaping(self):
        d = build_dashboard(tasks=[TaskItem("t", "dev", "<script>alert(1)</script>", "ready")])
        out = render_html(d)
        self.assertNotIn("<script>alert", out)
        self.assertIn("&lt;script&gt;", out)

    def test_seven_domain_sections(self):
        out = render_html(build_dashboard())
        for label in ("研究", "学習", "日常", "予定", "個人開発", "趣味", "キャリア"):
            self.assertIn(label, out)

    def test_privacy_guard_email(self):
        d = build_dashboard(tasks=[TaskItem("t", "dev", "連絡先 a@example.com", "ready")])
        with self.assertRaises(PrivacyViolation):
            render_html(d)

    def test_privacy_guard_token_and_url(self):
        for title in ("鍵 ghp_abcdefgh12345678", "参照 https://example.com/x"):
            d = build_dashboard(tasks=[TaskItem("t", "dev", title, "ready")])
            with self.assertRaises(PrivacyViolation):
                render_html(d)


class NotifyTest(unittest.TestCase):
    def test_sleeping_defers_immediate(self):
        r = route_notifications(
            [Notification("research", "重要", "important")], sleeping=True)
        self.assertEqual(r["counts"]["immediate"], 0)
        self.assertEqual(r["counts"]["digest"], 1)

    def test_failure_goes_morning_top_even_sleeping_and_off(self):
        r = route_notifications(
            [Notification("routine", "停止", "failure")],
            prefs={"routine": "off"}, sleeping=True)
        self.assertEqual(r["counts"]["morning_top"], 1)

    def test_immediate_pref_and_important(self):
        r = route_notifications(
            [Notification("study", "a"), Notification("dev", "b", "important"),
             Notification("hobby", "c")],
            prefs={"study": "immediate"})
        self.assertEqual(r["counts"]["immediate"], 2)
        self.assertEqual(r["counts"]["digest"], 1)

    def test_off_and_unknown_dropped_with_reason(self):
        r = route_notifications(
            [Notification("hobby", "a"), Notification("nope", "b")],
            prefs={"hobby": "off"})
        reasons = {e["reason"] for e in r["dropped"]}
        self.assertEqual(reasons, {"domain_off", "unknown_domain"})

    def test_bad_pref_rejected(self):
        with self.assertRaises(ValueError):
            route_notifications([], prefs={"research": "loud"})


if __name__ == "__main__":
    unittest.main()
