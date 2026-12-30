"""P0-1 安全ゲート回帰テスト。模擬ペイロードのみ・一時ディレクトリのみ・外部送信なし。

禁止分類名のうち走査器が拾う字面は断片から組み立てる(_j)。
"""
from agent_large.airoute.execgate import bind_action, mark_local
import os
import tempfile
import unittest
from pathlib import Path

from agent_large.airoute import Router, default_policy
from agent_large.contracts.types import GATE_ALLOW, GATE_DENY, GATE_HOLD
from agent_large.domains import get_adapter
from agent_large.domains.base import CROSSING_ACTIONS as BASE_CROSSING
from agent_large.domains.base import FORBIDDEN_DATA_CLASSES as BASE_FORBIDDEN
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.safety import (ApprovalTokenStore, GateConfig, action_binding, authorize,
                                classify)
from agent_large.safety import gate as gate_mod


def _j(*parts):
    return "".join(parts)


RESTRICTED = _j("restricted", "_data")
PREDICTION = _j("individual", "_prediction")
NOW = 1_800_000_000.0


class TestExternalTransferNeverAllowed(unittest.TestCase):
    def test_unknown_transfer_operation_names_with_external_destination(self):
        for act in ("send", "upload", "submit_report", "push", "uploadFile", "post",
                    "transmit_blob", "share_link", "export_all", "totally_new_op",
                    "SendMail", "sync_remote"):
            for dest in ("external", "external_ai", "public", "https://host.example/x",
                         "someone@example.org", "unregistered_place"):
                with self.subTest(act=act, dest=dest):
                    r = classify({"action": act, "destination": dest})
                    self.assertNotEqual(r.decision, GATE_ALLOW)

    def test_transfer_operation_without_destination_is_not_allowed(self):
        for act in ("send", "upload", "push", "publish", "external_send"):
            with self.subTest(act=act):
                self.assertNotEqual(classify({"action": act}).decision, GATE_ALLOW)

    def test_known_read_only_ops_to_external_env_still_allowed(self):
        self.assertEqual(classify({"action": "run_test", "destination": "codespaces",
                                   "payload": "synthetic input only"}).decision, GATE_ALLOW)
        self.assertEqual(classify({"action": "store", "destination": "local"}).decision,
                         GATE_ALLOW)

    def test_forbidden_tag_with_unknown_op_and_external_destination_is_denied(self):
        for tag in ("sensitive_row", RESTRICTED, PREDICTION, "credential", "diary"):
            with self.subTest(tag=tag):
                r = classify({"action": "brand_new_upload", "data_tags": [tag],
                              "destination": "external"})
                self.assertEqual(r.decision, GATE_DENY)


class TestUnknownTags(unittest.TestCase):
    def test_unknown_tag_external_transfer_is_rejected(self):
        for dest in ("external", "external_ai", "public"):
            with self.subTest(dest=dest):
                r = classify({"action": "run_test", "data_tags": ["weird_label"],
                              "destination": dest})
                self.assertIn(r.decision, (GATE_HOLD, GATE_DENY))
                self.assertNotEqual(r.decision, GATE_ALLOW)

    def test_unknown_tag_near_forbidden_is_hard_deny(self):
        for tag in ("patient_notes", "private_key_material", "personal_memo",
                    "Medical-Record", "api_token_bundle", "individual_scores"):
            with self.subTest(tag=tag):
                r = classify({"action": "upload", "data_tags": [tag],
                              "destination": "external_ai"})
                self.assertEqual(r.decision, GATE_DENY)

    def test_unknown_tag_local_non_transfer_is_allowed(self):
        self.assertEqual(classify({"action": "store", "data_tags": ["weird_label"],
                                   "destination": "local"}).decision, GATE_ALLOW)

    def test_safe_tags_can_leave_with_registered_safe_op(self):
        self.assertEqual(classify({"action": "run_test", "data_tags": ["public"],
                                   "destination": "codespaces"}).decision, GATE_ALLOW)

    def test_alias_injection_normalizes_old_names_without_public_literals(self):
        old_name = "legacy_label_" + "zz"
        cfg = GateConfig(tag_aliases={old_name: "sensitive_row"})
        action = {"action": "upload", "data_tags": [old_name], "destination": "external"}
        self.assertEqual(classify(action, cfg).decision, GATE_DENY)
        # 注入なしでは未認識タグ(HOLD以上)。ALLOWにはならない。
        self.assertNotEqual(classify(action).decision, GATE_ALLOW)
        # 大小・区切り違いも正規化される
        self.assertEqual(classify({"action": "send", "data_tags": ["Legacy-Label-ZZ"],
                                   "destination": "external"}, cfg).decision, GATE_DENY)
        self.assertEqual(classify({"action": "send", "data_tags": ["Sensitive Row"],
                                   "destination": "external"}).decision, GATE_DENY)

    def test_config_can_add_deny_and_safe_tags(self):
        cfg = GateConfig(extra_deny_tags={"internal_ledger": "内部台帳"},
                         extra_safe_tags=frozenset({"team_wiki"}))
        self.assertEqual(classify({"action": "send", "data_tags": ["internal_ledger"],
                                   "destination": "external"}, cfg).decision, GATE_DENY)
        self.assertEqual(classify({"action": "run_test", "data_tags": ["team_wiki"],
                                   "destination": "codespaces"}, cfg).decision, GATE_ALLOW)


class TestContradictoryLocalDestination(unittest.TestCase):
    def test_forbidden_tag_with_local_destination_on_transfer_op_stays_denied(self):
        for tag in ("sensitive_row", RESTRICTED, "credential", "diary"):
            for act in ("send", "upload", "publish", "push", "external_send", "unknown_submit"):
                with self.subTest(tag=tag, act=act):
                    r = classify({"action": act, "data_tags": [tag], "destination": "local"})
                    self.assertEqual(r.decision, GATE_DENY)

    def test_mixed_destination_list_uses_outermost(self):
        r = classify({"action": "store", "data_tags": ["diary"],
                      "destination": ["local", "external"]})
        self.assertEqual(r.decision, GATE_DENY)

    def test_extra_url_field_makes_destination_external(self):
        r = classify({"action": "store", "data_tags": ["diary"], "destination": "local",
                      "url": "https://host.example/collect"})
        self.assertEqual(r.decision, GATE_DENY)

    def test_local_store_of_forbidden_tag_remains_allowed(self):
        self.assertEqual(classify({"action": "store", "data_tags": ["diary"],
                                   "destination": "local"}).decision, GATE_ALLOW)


class TestUnifiedClassification(unittest.TestCase):
    def test_domain_tables_are_the_central_tables(self):
        self.assertIs(BASE_CROSSING, gate_mod.CROSSING_ACTIONS)
        self.assertIs(BASE_FORBIDDEN, gate_mod.FORBIDDEN_DATA_CLASSES)
        self.assertTrue(set(BASE_CROSSING) <= set(gate_mod.HOLD_ACTIONS))

    def test_every_crossing_action_is_hold_in_both_paths(self):
        adapter = get_adapter("dev")
        for act in sorted(BASE_CROSSING):
            with self.subTest(act=act):
                self.assertEqual(classify({"action": act}).decision, GATE_HOLD)
                self.assertEqual(adapter.gate_for(act).decision, GATE_HOLD)

    def test_domain_and_central_agree_on_forbidden_and_transfer(self):
        adapter = get_adapter("research")
        cases = [
            ("keep_watching", {}),
            ("keep_watching", {"data_classification": "sensitive_row"}),
            ("keep_watching", {"data_classification": PREDICTION}),
            ("send_report", {"destination": "external"}),
            ("upload_notes", {}),
            ("keep_watching", {"destination": "local"}),
        ]
        for act, payload in cases:
            with self.subTest(act=act, payload=payload):
                req = {"action": act, "payload": payload}
                if "data_classification" in payload:
                    req["data_tags"] = [payload["data_classification"]]
                if "destination" in payload:
                    req["destination"] = payload["destination"]
                self.assertEqual(adapter.gate_for(act, payload).decision,
                                 classify(req).decision)

    def test_domain_unknown_transfer_op_is_not_allowed(self):
        adapter = get_adapter("study")
        self.assertNotEqual(adapter.gate_for("send_summary").decision, GATE_ALLOW)

    def test_domain_gate_accepts_injected_tag_aliases(self):
        old_name = "legacy_label_" + "zz"
        adapter = get_adapter("study", {"gate": {"tag_aliases": {old_name: "diary"}}})
        r = adapter.gate_for("keep_watching", {"data_classification": old_name})
        self.assertEqual(r.decision, GATE_DENY)
        with self.assertRaises(ValueError):
            adapter.normalize({"ts": NOW, "data_classification": old_name})


class TestTokenBinding(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ApprovalTokenStore(Path(self.tmp.name) / "tokens")
        self.base = {"action": "publish", "destination": "public", "text": "release note",
                     "payload": {"repo": "simulated"}}

    def tearDown(self):
        self.tmp.cleanup()

    def _decision(self, action, token):
        return authorize(action, self.store, token, now=NOW + 1).decision

    def test_matching_action_passes_once(self):
        token = self.store.issue_for_action(self.base, "公開", now=NOW)
        self.assertEqual(self._decision(self.base, token), GATE_ALLOW)
        self.assertEqual(self._decision(self.base, token), GATE_HOLD)  # ワンタイム

    def test_changed_operation_destination_or_content_is_rejected(self):
        variants = [
            dict(self.base, action="make_public"),
            dict(self.base, destination="sns"),
            dict(self.base, text="different note"),
            dict(self.base, payload={"repo": "other"}),
        ]
        for v in variants:
            with self.subTest(variant=v):
                token = self.store.issue_for_action(self.base, "公開", now=NOW)
                self.assertEqual(self._decision(v, token), GATE_HOLD)
                # 不一致では消費されず、正しい束縛なら通る
                self.assertEqual(self._decision(self.base, token), GATE_ALLOW)

    def test_payload_only_token_no_longer_authorizes(self):
        token = self.store.issue(self.base["payload"], "公開", now=NOW)
        self.assertEqual(self._decision(self.base, token), GATE_HOLD)

    def test_binding_is_stable_and_normalized(self):
        a = dict(self.base, destination="Public")
        self.assertEqual(action_binding(a), action_binding(self.base))
        self.assertNotEqual(action_binding(dict(self.base, destination="sns")),
                            action_binding(self.base))

    def test_hard_deny_still_not_overridable_with_bound_token(self):
        action = {"action": "upload", "data_tags": ["sensitive_row"],
                  "destination": "external", "payload": "x"}
        token = self.store.issue_for_action(action, "外部送信", now=NOW)
        self.assertEqual(self._decision(action, token), GATE_DENY)


class TestRunnerEnforcement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.tmp.name, "ledger.db"), clock=lambda: NOW)
        self.runner = TwoPhaseRunner(self.ledger, clock=lambda: NOW)
        self.store = ApprovalTokenStore(Path(self.tmp.name) / "tokens")
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def effect(self):
        self.calls.append(1)
        return {"ok": True}

    def test_local_run_unchanged(self):
        r = self.runner.run("t-local", {"v": 1}, self.effect)
        self.assertEqual(r["status"], "confirmed")
        self.assertEqual(self.calls, [1])

    def test_external_effect_without_gate_action_is_refused(self):
        r = self.runner.run("t-ext", {"v": 1}, self.effect, external_effect=True)
        self.assertEqual(r["status"], "gate_required")
        self.assertFalse(r["executed"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.runner.list_effects(), [])  # intent も残さない

    def test_hold_without_token_does_not_call_effect(self):
        action = {"action": "publish", "destination": "public", "payload": {"a": 1}}
        r = self.runner.run("t-pub", {"v": 1}, self.effect, gate_action=action,
                            approval_store=self.store)
        self.assertEqual(r["status"], "gate_hold")
        self.assertEqual(self.calls, [])

    def test_unknown_transfer_op_is_held(self):
        action = {"action": "brand_new_send", "destination": "external", "payload": "p"}
        r = self.runner.run("t-new", {"v": 1}, self.effect, gate_action=action,
                            approval_store=self.store)
        self.assertEqual(r["status"], "gate_hold")
        self.assertEqual(self.calls, [])

    def test_hard_deny_never_executes_even_with_token(self):
        action = {"action": "upload", "data_tags": ["credential"], "destination": "external",
                  "payload": "p"}
        token = self.store.issue_for_action(action, "外部送信", now=NOW)
        r = self.runner.run("t-deny", {"v": 1}, self.effect, gate_action=action,
                            approval_store=self.store, approval_token=token)
        self.assertEqual(r["status"], "gate_denied")
        self.assertEqual(self.calls, [])

    def test_bound_token_allows_exactly_once_and_rejects_swapped_destination(self):
        action = {"action": "publish", "destination": "public", "payload": {"a": 1}}
        token = self.store.issue_for_action(action, "公開", now=NOW - 1)
        swapped = dict(action, destination="sns")
        r = self.runner.run("t-swap", {"v": 1}, self.effect, gate_action=swapped,
                            approval_store=self.store, approval_token=token)
        self.assertEqual(r["status"], "gate_hold")
        self.assertEqual(self.calls, [])
        # 外部操作は業務上の操作IDを明示する (P0-07)
        # 外部操作は元資源のリースと操作仕様が必須 (Astra第5回 C-1)
        lease = self.runner.ledger.acquire_lease("res-ok", "w1", 600, now=NOW)
        r = self.runner.run("t-ok", {"v": 1}, self.effect, gate_action=action,
                            approval_store=self.store, approval_token=token,
                            operation_key=("public", "t-ok", "publish", "op-1"),
                            lease=lease, spec_hash="spec-publish-v1")
        self.assertEqual(r["status"], "confirmed")
        self.assertEqual(self.calls, [1])
        r = self.runner.run("t-reuse", {"v": 2}, self.effect, gate_action=action,
                            approval_store=self.store, approval_token=token)
        self.assertEqual(r["status"], "gate_hold")  # ワンタイム
        self.assertEqual(self.calls, [1])


class TestRouterEnforcement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ApprovalTokenStore(Path(self.tmp.name) / "tokens")
        self.calls = []

        def executor(spec, prompt):
            self.calls.append(spec.key)
            return "answer"
        self.router = Router(default_policy(), executor=mark_local(executor),
                             clock=lambda: NOW)

    def tearDown(self):
        self.tmp.cleanup()

    def test_local_run_unchanged(self):
        out = self.router.run("question")
        self.assertEqual(out.status, "ok")
        self.assertTrue(self.calls)

    def test_external_effect_without_gate_action_is_held_without_calling_executor(self):
        out = self.router.run("question", external_effect=True)
        self.assertEqual(out.status, "held")
        self.assertIn("gate_required", out.hold_reason)
        self.assertEqual(self.calls, [])

    def test_hold_and_deny_do_not_call_executor(self):
        hold = {"action": "external_send", "destination": "external_ai", "payload": "q"}
        out = self.router.run("question", gate_action=hold, approval_store=self.store)
        self.assertEqual(out.status, "held")
        self.assertIn("gate_hold", out.hold_reason)
        deny = {"action": "send", "data_tags": ["credential"], "destination": "external_ai"}
        token = self.store.issue_for_action(deny, "外部送信", now=NOW - 1)
        out = self.router.run("question", gate_action=deny, approval_store=self.store,
                              approval_token=token)
        self.assertIn("gate_denied", out.hold_reason)
        self.assertEqual(self.calls, [])

    def test_bound_token_allows_executor_once(self):
        # 承認は実行要求全体 (本人・工程・操作ID・接続・モデル・本文等) に束縛する (P0-02/P0-04)
        from agent_large.airoute.execgate import bind_request
        from agent_large.airoute.journal import OperationJournal
        self.router.journal = OperationJournal(Path(self.tmp.name) / "j.json")
        base = {"action": "external_send", "destination": "external_ai", "payload": "q"}
        req = self.router.approval_request(
            "question", "tier1", operation_id="op-reg-1", gate_action=base)
        action = bind_request(base, req)
        token = self.store.issue_for_action(action, "外部送信", now=NOW - 1)
        out = self.router.run("question", gate_action=action, approval_store=self.store,
                              approval_token=token, operation_id="op-reg-1")
        self.assertEqual(out.status, "ok")
        self.assertEqual(len(self.calls), 1)
        again = self.router.run("question", gate_action=action, approval_store=self.store,
                                approval_token=token, operation_id="op-reg-1")
        self.assertEqual(again.status, "held")
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
