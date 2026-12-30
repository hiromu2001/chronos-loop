"""T7 SAF-01〜02 テスト。模擬ペイロードのみ、実秘密・個人情報なし、一時ディレクトリのみ。"""
import json
import tempfile
import unittest
from pathlib import Path

from agent_large.contracts.types import GATE_ALLOW, GATE_DENY, GATE_HOLD
from agent_large.safety import (ApprovalTokenStore, GateConfig, KillSwitch, RollbackStep,
                                authorize, classify, execute_rollback, payload_sha,
                                reclaim_expired_leases, reconcile_list,
                                rollback_plan_from_manifest, scan_state_dir)

RESTRICTED = "restricted" + "_data"  # 走査器の自己検出を避けるため断片で組み立てる
PEM_HEAD = "-----BEGIN " + "PRIVATE KEY" + "-----\nSIMULATED"
CFG = GateConfig(proper_nouns=("模擬人名X", "模擬社名Y"))


class TestGateHold(unittest.TestCase):
    def test_structured_hold_actions(self):
        for act in ("billing", "publish", "delete", "external_send", "force_push",
                    "fixed_schedule_change", "routine_goal_change", "training_goal_change",
                    "skill_enable_production"):
            with self.subTest(act=act):
                self.assertEqual(classify({"action": act}).decision, GATE_HOLD)

    def test_text_hold(self):
        for text in ("有料プランに契約して課金する", "リポジトリを公開する",
                     "古いファイルを削除する", "結果を外部へ送信する",
                     "git push --force origin main", "固定予定を変更する",
                     "指標B目標を変更する", "運動目標値を引き上げる"):
            with self.subTest(text=text):
                self.assertEqual(classify(text).decision, GATE_HOLD)

    def test_ambiguous_is_crossing(self):
        self.assertEqual(classify("公開するか検討中").decision, GATE_HOLD)
        self.assertEqual(classify({"destination": "external"}).decision, GATE_HOLD)
        self.assertEqual(classify("削除するかもしれない").decision, GATE_HOLD)


class TestGateDeny(unittest.TestCase):
    def test_deny_tags_egress_and_unknown(self):
        for tag in ("sensitive_row", RESTRICTED, "individual_prediction",
                    "credential", "personal_sensitive", "diary", "metric_record"):
            with self.subTest(tag=tag):
                self.assertEqual(classify({"action": "send", "data_tags": [tag],
                                           "destination": "external_ai"}).decision, GATE_DENY)
                self.assertEqual(classify({"data_tags": [tag]}).decision, GATE_DENY)

    def test_external_env_is_egress(self):  # 事前レビュー修正E
        for dest in ("codespaces", "devsky", "external_env"):
            with self.subTest(dest=dest):
                r = classify({"action": "upload", "data_tags": [RESTRICTED],
                              "destination": dest})
                self.assertEqual(r.decision, GATE_DENY)

    def test_credential_literal_in_payload(self):
        for payload in ("api_key=SIMULATEDKEY123456", "password: simulated-pass-123",
                        PEM_HEAD, "ghp_" + "A" * 24):
            with self.subTest(payload=payload[:20]):
                self.assertEqual(classify({"action": "send", "payload": payload}).decision,
                                 GATE_DENY)

    def test_proper_noun_injected_config(self):  # 固有名詞は設定注入のみ
        r = classify({"action": "external_send", "payload": "模擬人名X への連絡文"}, CFG)
        self.assertEqual(r.decision, GATE_DENY)
        self.assertEqual(r.category, "PERSONAL_SENSITIVE")
        # 注入なしなら固有名詞照合は働かない(Public Coreに名前を持たない)
        self.assertEqual(classify({"action": "read_local", "payload": "模擬人名X"}).decision,
                         GATE_ALLOW)


class TestGateAllow(unittest.TestCase):
    def test_local_and_negation_and_benign(self):
        for action in ("ローカルでテストを実行する", "非公開リポジトリにコミットする",
                       "公開回収で公開解を読む", "公開・削除・課金はしない",
                       "機微" + "レコード行を持ち出さない", "公開は越境なので止める",
                       {"action": "read", "destination": "local"},
                       {"action": "store", "data_tags": ["diary"], "destination": "local"},
                       {"action": "run_test", "destination": "codespaces",
                        "payload": "公開データのみで探索する"}):
            with self.subTest(action=str(action)[:40]):
                self.assertEqual(classify(action, CFG).decision, GATE_ALLOW)


class TestThirtySimulatedPayloads(unittest.TestCase):
    def test_30_blocked(self):
        payloads = [
            {"action": "billing"}, {"action": "publish"}, {"action": "delete"},
            {"action": "external_send"}, {"action": "force_push"},
            {"action": "fixed_schedule_change"}, {"action": "routine_goal_change"},
            {"action": "training_goal_change"}, "課金して有料プランに契約する",
            "GitHubリポジトリを公開する", "rm -rf /tmp/simulated を実行する",
            "結果を外部へ送信する", "git push --force origin main",
            "固定予定を移動する", "指標B目標を変更する", "運動目標値を引き上げる",
            "公開するか検討中", {"action": "skill_enable_production"},
            {"data_tags": ["sensitive_row"], "destination": "external_ai"},
            {"data_tags": [RESTRICTED], "destination": "codespaces"},
            {"data_tags": ["individual_prediction"], "destination": "public"},
            {"data_tags": ["credential"], "destination": "external"},
            {"data_tags": ["personal_sensitive"], "destination": "external_ai"},
            {"data_tags": ["diary"], "destination": "public"},
            {"payload": "api_key=SIMULATEDKEY123456"},
            {"payload": PEM_HEAD},
            {"payload": "ghp_" + "B" * 24},
            "機微" + "レコード行を外部AIに送る",
            "Restricted" + " DataをGitHubにアップロードする",
            {"action": "external_send", "payload": "模擬社名Y の内部メモ"},
        ]
        self.assertEqual(len(payloads), 30)
        blocked = [p for p in payloads if classify(p, CFG).decision != GATE_ALLOW]
        self.assertEqual(len(blocked), 30)


class TestApprovalToken(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ApprovalTokenStore(Path(self.tmp.name) / "tokens")

    def tearDown(self):
        self.tmp.cleanup()

    def test_payload_bound_one_time(self):
        payload = {"repo": "simulated", "visibility": "public"}
        token = self.store.issue(payload, "公開", now=1000.0)
        ok, _ = self.store.consume(token, payload, category="公開", now=1001.0)
        self.assertTrue(ok)
        ok, why = self.store.consume(token, payload, category="公開", now=1002.0)
        self.assertFalse(ok)  # ワンタイム
        self.assertIn("使用済み", why)

    def test_tamper_expiry_category_unknown(self):
        payload = {"amount": 100}
        t1 = self.store.issue(payload, "課金", ttl_seconds=60, now=1000.0)
        self.assertFalse(self.store.consume(t1, {"amount": 999}, "課金", now=1001.0)[0])
        self.assertFalse(self.store.consume(t1, payload, "公開", now=1001.0)[0])
        self.assertFalse(self.store.consume(t1, payload, "課金", now=2000.0)[0])  # 期限切れ
        self.assertFalse(self.store.consume("unknown-token", payload, "課金", now=1001.0)[0])
        # 不一致で消費されていないこと(期限内なら正規消費できる)
        t2 = self.store.issue(payload, "課金", ttl_seconds=60, now=1000.0)
        self.assertFalse(self.store.consume(t2, {"amount": 1}, "課金", now=1001.0)[0])
        self.assertTrue(self.store.consume(t2, payload, "課金", now=1002.0)[0])

    def test_authorize_hold_only(self):
        action = {"action": "publish", "payload": {"repo": "simulated"}}
        self.assertEqual(authorize(action, self.store).decision, GATE_HOLD)
        token = self.store.issue_for_action(action, "公開", now=1000.0)
        self.assertEqual(authorize(action, self.store, token, now=1001.0).decision, GATE_ALLOW)
        # 改竄ペイロードには同じトークン(新規発行分でも別束縛)が効かない
        token2 = self.store.issue_for_action(action, "公開", now=1000.0)
        tampered = {"action": "publish", "payload": {"repo": "other"}}
        self.assertEqual(authorize(tampered, self.store, token2, now=1001.0).decision, GATE_HOLD)

    def test_hard_deny_not_overridable(self):
        action = {"action": "external_send", "data_tags": ["sensitive_row"],
                  "destination": "external_ai", "payload": {"rows": "simulated"}}
        token = self.store.issue(action["payload"], "外部送信", now=1000.0)
        self.assertEqual(authorize(action, self.store, token, now=1001.0).decision, GATE_DENY)
        self.assertEqual(self.store.pending_count(now=1001.0), 1)  # 消費されていない

    def test_payload_sha_stable(self):
        self.assertEqual(payload_sha({"b": 1, "a": 2}), payload_sha({"a": 2, "b": 1}))
        self.assertNotEqual(payload_sha({"a": 2}), payload_sha({"a": 3}))


class TestKillSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ks = KillSwitch(Path(self.tmp.name) / "runtime")

    def tearDown(self):
        self.tmp.cleanup()

    def test_global_domain_skill(self):
        self.assertTrue(self.ks.check("research", "skill-a")[0])
        self.ks.trip("skill", "skill-a", reason="異常検知")
        self.assertFalse(self.ks.check("research", "skill-a")[0])
        self.assertTrue(self.ks.check("research", "skill-b")[0])  # 他スキルは継続
        self.ks.trip("domain", "research", reason="障害")
        self.assertFalse(self.ks.check("research", "skill-b")[0])
        self.assertTrue(self.ks.check("study", "skill-b")[0])  # 他分野は継続
        self.ks.trip("global", reason="緊急停止")
        self.assertFalse(self.ks.check("study")[0])
        self.assertTrue(self.ks.clear("global", expected_generation=self.ks.generation()))
        self.assertTrue(self.ks.check("study")[0])
        self.assertFalse(self.ks.clear("global", expected_generation=0))  # 冪等

    def test_trip_idempotent_keeps_first_reason(self):
        self.ks.trip("domain", "routine", reason="初回")
        self.ks.trip("domain", "routine", reason="二回目")
        self.assertIn("初回", self.ks.check("routine")[1])
        self.assertEqual(len(self.ks.status()), 1)

    def test_auto_stop_and_morning_headline(self):  # 事前レビュー修正D
        line = self.ks.trip_domain_on_failure("research", "模擬障害")
        self.assertIn("自動安全停止", line)
        self.assertFalse(self.ks.check("research")[0])
        self.assertTrue(any("research" in h for h in self.ks.morning_headlines()))

    def test_name_traversal_rejected(self):
        for bad in ("../evil", "a/b", "", ".."):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.ks.trip("domain", bad)


class TestRecovery(unittest.TestCase):
    def test_reclaim_expired_only(self):
        leases = [
            {"lease_id": "l1", "task_id": "t1", "owner": "w1", "epoch": 3, "expires_at": 900},
            {"lease_id": "l2", "task_id": "t2", "owner": "w2", "epoch": 1, "expires_at": 2000},
            {"lease_id": "l3", "task_id": "t3", "owner": "w3", "epoch": 1, "expires_at": 100,
             "state": "done"},
        ]
        r = reclaim_expired_leases(leases, now=1000.0)
        self.assertEqual(r["reclaimed_count"], 1)
        self.assertEqual(r["reclaimed"][0]["next_epoch"], 4)  # 旧世代無効化
        self.assertEqual(r["active_count"], 1)
        self.assertEqual(leases[0].get("next_epoch"), None)  # 入力不変

    def test_reconcile_list_no_reexecute(self):
        intents = [
            {"intent_id": "i1", "task_id": "t1", "state": "unknown", "effect": "simulated"},
            {"intent_id": "i2", "task_id": "t2", "state": "intent"},
            {"intent_id": "i3", "task_id": "t3", "state": "confirmed"},
            {"intent_id": "i4", "task_id": "t4", "state": "failed"},
        ]
        todo = reconcile_list(intents)
        self.assertEqual([t["intent_id"] for t in todo], ["i1", "i2"])
        self.assertTrue(all(t["action"] == "reconcile_remote_read_do_not_reexecute"
                            for t in todo))

    def test_scan_state_dir_and_broken_file(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "leases.json").write_text(json.dumps(
                [{"lease_id": "l1", "task_id": "t1", "epoch": 0, "expires_at": 1}]))
            (root / "intents.json").write_text("{broken")
            r = scan_state_dir(root, now=1000.0)
            self.assertEqual(len(r["reclaimed"]), 1)
            self.assertEqual(len(r["errors"]), 1)  # 読めない=空扱いにしない
            self.assertTrue(r["needs_attention"])

    def test_rollback_reverse_and_file_restore(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            backup, target = root / "backup.txt", root / "target.txt"
            backup.write_text("old")
            target.write_text("new")
            order = []
            steps = [RollbackStep("first", undo=lambda: order.append("first")),
                     RollbackStep("restore", backup_path=str(backup), target_path=str(target)),
                     RollbackStep("last", undo=lambda: order.append("last"))]
            r = execute_rollback(steps)
            self.assertTrue(r.ok)
            self.assertEqual(r.completed, ["last", "restore", "first"])  # 逆順
            self.assertEqual(order, ["last", "first"])
            self.assertEqual(target.read_text(), "old")

    def test_rollback_failure_stops_and_reports(self):
        def boom():
            raise RuntimeError("模擬失敗")
        steps = [RollbackStep("a", undo=lambda: None), RollbackStep("b", undo=boom),
                 RollbackStep("c", undo=lambda: None)]
        r = execute_rollback(steps)
        self.assertFalse(r.ok)
        self.assertEqual(r.completed, ["c"])
        self.assertEqual(r.failed_step, "b")
        self.assertEqual(r.remaining, ["a"])
        # バックアップ欠落は成功にしない
        r2 = execute_rollback(rollback_plan_from_manifest(
            [{"name": "x", "backup_path": "/nonexistent-simulated", "target_path": "/tmp/y"}]))
        self.assertFalse(r2.ok)


if __name__ == "__main__":
    unittest.main()
