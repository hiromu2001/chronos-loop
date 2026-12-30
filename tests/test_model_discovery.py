"""既存CLI検出と Muse 一級候補の受入試験 (設計書 §8 T1〜T25)。

偽CLIは「起動されると印ファイルを作る」スクリプト。印がなければ
起動されていない証拠になる。実CLI・実通信・ログインは一切しない。
"""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_large.airoute import (
    MUSE_TARGET, AdapterRegistry, ExecutorResult, ProfileError,
    ProfileStore, recommend, same_model,
    validate_profile, validate_recommendation,
)
from agent_large.airoute import discovery
from tests.consent_helper import StageWorkflow as _StageWorkflow
from agent_large.local_loop import doctor
from agent_large.publish import extract_clean


def StageWorkflow(*args, **kwargs):  # noqa: N802
    """単段の隔離試験用: 工程順の強制を明示的に外す (P0-05)。

    本番の既定は strict_order=True。ここでは1工程だけを単独で試すため、
    試験側が明示的に外している (工程順そのものの試験は別ファイルで strict)。"""
    kwargs.setdefault("strict_order", False)
    return _StageWorkflow(*args, **kwargs)

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "model_setup", ROOT / "scripts" / "model_setup.py")
model_setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(model_setup)

NOW = 1_700_000_000.0


def draft_chatgpt():
    return {
        "schema_version": 1, "revision": 0, "preference": "balanced",
        "connections": {"chatgpt": {"adapter": "unregistered",
                                    "billing": None, "label": "ChatGPT"}},
        "candidates": {}, "roles": {},
    }


def codex_profile(billing="subscription_only", on_unavailable="ask"):
    return {
        "schema_version": 1, "revision": 0, "preference": "balanced",
        "muse": {"enabled": True, "identity": None},
        "connections": {"codex": {"adapter": "codex", "billing": billing,
                                  "origin": "detected"}},
        "candidates": {"a": {"connection": "codex", "model": "model-a"}},
        "roles": {
            "design": {"mode": "manual", "target": "a", "effort": "high",
                       "on_unavailable": on_unavailable},
            "implementation": {"mode": "manual", "target": MUSE_TARGET,
                               "effort": None, "on_unavailable": "ask"},
            "review": {"mode": "manual", "target": "a", "effort": "high",
                       "on_unavailable": "ask"},
        },
    }


def muse_only_profile():
    return {
        "schema_version": 1, "revision": 0, "muse_only": True,
        "connections": {}, "candidates": {},
        "roles": {role: {"mode": "manual", "target": MUSE_TARGET,
                         "effort": None, "on_unavailable": "ask"}
                  for role in ("design", "implementation", "review")},
    }


class FakeCli:
    """起動されると印ファイルを作る偽CLIを置く。"""

    def __init__(self, bindir: Path):
        self.bindir = bindir
        self.marker = bindir / "executed.marker"

    def install(self, name: str, mode=0o755):
        path = self.bindir / name
        path.write_text(f"#!/bin/sh\ntouch {self.marker}\n", encoding="utf-8")
        path.chmod(mode)
        return path


class DiscoveryTestBase(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self._bin = tempfile.TemporaryDirectory()
        self.root = Path(self._root.name)
        self.bindir = Path(self._bin.name)
        self.fake = FakeCli(self.bindir)
        self.path_env = str(self.bindir)

    def tearDown(self):
        self._root.cleanup()
        self._bin.cleanup()

    def op(self, operation, payload=None, **kw):
        kw.setdefault("root", str(self.root))
        kw.setdefault("now", NOW)
        kw.setdefault("path_env", self.path_env)
        return model_setup.run_operation(operation, payload or {}, **kw)

    def save_draft(self, draft=None):
        store = ProfileStore(self.root, "default")
        store.save_draft(draft or draft_chatgpt(), expected_revision=0)
        return store

    def apply(self, profile):
        result, code = self.op("apply", {"profile": profile,
                                         "expected_revision": 0})
        self.assertEqual(code, 0, result)
        return result


class ProbeConsentTest(DiscoveryTestBase):
    def test_t1_no_probe_without_consent_in_read_operations(self):
        self.fake.install("codex")
        self.save_draft()
        calls = []
        real_which = discovery.shutil.which

        def counting_which(name, path=None):
            calls.append(name)
            return real_which(name, path=path)

        with mock.patch.object(discovery.shutil, "which", counting_which):
            for operation, payload in (
                    ("show", {}), ("preview", {}), ("recommend", {}),
                    ("plan", {})):
                self.op(operation, payload)
            doctor(self.root, probe=False)
        known = {name for cli in discovery.KNOWN_CLIS.values()
                 for name in cli.executables}
        self.assertEqual([c for c in calls if c in known], [])
        self.assertFalse(self.fake.marker.exists())

    def test_t2_detect_without_consent_holds_and_creates_nothing(self):
        self.fake.install("codex")
        store = self.save_draft()
        result, code = self.op("detect", {})
        self.assertEqual((code, result["reason_code"]),
                         (3, "probe_not_approved"))
        self.assertFalse(store.discovery_path.exists())
        self.assertFalse(self.fake.marker.exists())

    def test_t3_stdin_self_declared_consent_is_invalid(self):
        self.fake.install("codex")
        self.save_draft()
        result, code = self.op("detect", {
            "approved": True, "consent": "local_probe:chatgpt",
            "host_consent": ["local_probe:chatgpt"]})
        self.assertEqual((code, result["reason_code"]),
                         (3, "probe_not_approved"))
        result, code = self.op("consent", {"grants": [
            {"kind": "local_probe", "targets": ["chatgpt"]}]})
        self.assertEqual(result["grants"], [])
        self.assertFalse(self.fake.marker.exists())

    def test_t4_t9_t10_detect_finds_without_executing_or_leaking(self):
        self.fake.install("codex")
        store = self.save_draft()
        draft_before = store.draft_path.read_bytes()
        result, code = self.op(
            "detect", {}, host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0, result)
        entry = result["detection"]["entries"]["codex"]
        self.assertTrue(entry["found"])
        # アダプター未登録なら「見つかったけど未対応」と正直に出す
        self.assertEqual(entry["state"], "unsupported")
        self.assertFalse(self.fake.marker.exists())  # 起動していない
        self.assertEqual(store.draft_path.read_bytes(), draft_before)
        text = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(str(self.bindir), text)  # フルパスを出さない
        self.assertNotIn("sha256", text)
        # 採用後の profile にもパス・ハッシュは入らない
        self.apply(codex_profile())
        saved = store.load()
        saved_text = json.dumps(saved)
        self.assertNotIn(str(self.bindir), saved_text)
        self.assertNotIn("sha256", saved_text)
        self.assertEqual(saved["connections"]["codex"]["origin"], "detected")

    def test_t4_registered_adapter_is_detected(self):
        self.fake.install("codex")
        self.save_draft()
        registry = AdapterRegistry()
        registry.register("codex", family="chatgpt", executables=("codex",))
        result, code = self.op("detect", {}, registry=registry,
                               host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0)
        self.assertEqual(result["detection"]["entries"]["codex"]["state"],
                         "detected")
        self.assertFalse(self.fake.marker.exists())

    def test_t5_unselected_family_is_not_probed(self):
        self.fake.install("codex")
        self.fake.install("claude")
        self.save_draft()
        calls = []
        real_which = discovery.shutil.which

        def counting_which(name, path=None):
            calls.append(name)
            return real_which(name, path=path)

        with mock.patch.object(discovery.shutil, "which", counting_which):
            result, code = self.op(
                "detect", {}, host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["codex"])  # 選んでいない系統は調べない
        entries = result["detection"]["entries"]
        # 選んでいない系統は通常出力にも載せない (受入16)
        self.assertNotIn("claude", entries)

    def test_t6_local_probe_is_single_use_and_expires(self):
        self.fake.install("codex")
        self.save_draft()
        _, code = self.op("detect", {},
                          host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0)
        result, code = self.op("detect", {})  # 1回使ったら失効
        self.assertEqual((code, result["reason_code"]),
                         (3, "probe_not_approved"))
        # 15分を過ぎても失効
        self.op("consent", {}, host_consent=["local_probe:chatgpt"])
        result, code = self.op("detect", {}, now=NOW + 16 * 60)
        self.assertEqual((code, result["reason_code"]),
                         (3, "probe_not_approved"))

    def test_t7_untrusted_locations_are_not_adopted(self):
        self.save_draft()
        # 作業ルート配下の同名ファイル
        root_bin = self.root / "bin"
        root_bin.mkdir()
        FakeCli(root_bin).install("codex")
        result, code = self.op(
            "detect", {}, path_env=f".:{root_bin}",
            host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0)
        self.assertEqual(result["detection"]["entries"]["codex"]["state"],
                         "not_found")
        # 誰でも書き込めるディレクトリ
        self.fake.install("codex")
        self.bindir.chmod(0o777)
        try:
            result, code = self.op(
                "detect", {}, host_consent=["local_probe:chatgpt"])
        finally:
            self.bindir.chmod(0o755)
        self.assertEqual(result["detection"]["entries"]["codex"]["state"],
                         "not_found")
        # 誰でも書き込める実行ファイル本体
        self.fake.install("codex", mode=0o777)
        result, code = self.op(
            "detect", {}, host_consent=["local_probe:chatgpt"])
        self.assertEqual(result["detection"]["entries"]["codex"]["state"],
                         "untrusted_location")
        self.assertFalse(self.fake.marker.exists())

    def test_t8_unknown_adapter_is_unsupported_without_path_lookup(self):
        draft = draft_chatgpt()
        draft["connections"]["chatgpt"]["adapter"] = "demo_unknown"
        self.save_draft(draft)
        result, code = self.op(
            "detect", {}, host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0)
        entry = result["detection"]["entries"]["demo_unknown"]
        self.assertEqual(entry["state"], "unsupported")
        self.assertEqual(entry["reason_code"], "adapter_not_known")

    def test_grant_for_unselected_family_is_invalid(self):
        self.save_draft()
        result, code = self.op(
            "consent", {}, host_consent=["local_probe:claude"])
        self.assertEqual((code, result["reason_code"]),
                         (2, "invalid_host_consent"))
        result, _ = self.op("consent", {})
        self.assertEqual(result["grants"], [])

    def test_revoke_via_stdin_is_allowed(self):
        self.save_draft()
        self.op("consent", {}, host_consent=["local_probe:chatgpt"])
        result, _ = self.op("consent", {})
        grant_id = result["grants"][0]["id"]
        result, code = self.op("consent", {"revoke": [grant_id]})
        self.assertEqual((code, result["revoked"]), (0, 1))
        self.assertEqual(result["grants"], [])


class VerifyAndSendGateTest(DiscoveryTestBase):
    def _registry_with_probe(self, probe_calls, status="ready"):
        registry = AdapterRegistry()

        def status_probe(realpath, connection_id, profile):
            probe_calls.append(realpath)
            # 安全側更新 (P0-03): 接続単位の ready は配布されないため候補別に返す
            cands = {cid: status for cid, c in (profile.get("candidates") or {}).items()
                     if isinstance(c, dict) and c.get("connection") == connection_id}
            return {"status": status, "candidates": cands}

        registry.register(
            "codex", lambda spec, prompt: ExecutorResult(
                status="ok", answer="外部の成果", sent=True),
            family="chatgpt", executables=("codex",),
            status_probe=status_probe,
            # 対応思考量が不明のままでは実行しない (P0-03) ため、試験用の
            # 接続は対応する思考量を明示する。
            supported_efforts=("low", "medium", "high", "xhigh"))
        return registry

    def _detect_and_apply(self, registry):
        self.fake.install("codex")
        self.save_draft()
        _, code = self.op("detect", {}, registry=registry,
                          host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0)
        self.apply(codex_profile())

    def test_t11_verify_needs_auth_check_consent(self):
        probe_calls = []
        registry = self._registry_with_probe(probe_calls)
        self._detect_and_apply(registry)
        result, code = self.op("verify", {"connection_id": "codex"},
                               registry=registry)
        self.assertEqual((code, result["reason_code"]),
                         (3, "auth_check_not_approved"))
        self.assertEqual(probe_calls, [])  # 何も起動していない
        result, code = self.op(
            "verify", {"connection_id": "codex"}, registry=registry,
            host_consent=["auth_check:codex"])
        self.assertEqual((code, result["reason_code"]), (0, "ready"))
        self.assertEqual(len(probe_calls), 1)
        self.assertFalse(self.fake.marker.exists())

    def test_t12_changed_binary_revokes_and_never_launches(self):
        probe_calls = []
        registry = self._registry_with_probe(probe_calls)
        self._detect_and_apply(registry)
        self.op("consent", {}, host_consent=["auth_check:codex",
                                             "send:codex"])
        # 検出後に実行ファイルを書き換える
        (self.bindir / "codex").write_text("#!/bin/sh\necho changed\n",
                                           encoding="utf-8")
        (self.bindir / "codex").chmod(0o755)
        result, code = self.op("verify", {"connection_id": "codex"},
                               registry=registry)
        self.assertEqual((code, result["reason_code"]),
                         (3, "binary_changed"))
        self.assertEqual(result["state"], "changed")
        self.assertEqual(probe_calls, [])
        result, _ = self.op("consent", {})
        self.assertEqual(result["grants"], [])  # 許可は失効

    def test_send_gate_blocks_until_send_consent(self):
        probe_calls = []
        registry = self._registry_with_probe(probe_calls)
        self._detect_and_apply(registry)
        self.op("verify", {"connection_id": "codex"}, registry=registry,
                host_consent=["auth_check:codex"])
        executors = {"a": lambda spec, prompt: ExecutorResult(
            status="ok", answer="外部の成果", sent=True)}
        result, code = self.op(
            "run-stage", {"role": "design", "prompt": "設計して",
                          "job_id": "job-1"}, executors=executors)
        self.assertEqual((code, result["reason_code"]),
                         (3, "send_not_approved"))
        result, code = self.op(
            "run-stage", {"role": "design", "prompt": "設計して",
                          "job_id": "job-1"}, executors=executors,
            registry=registry, host_consent=["send:codex"])
        self.assertEqual((code, result["status"]), (0, "ok"))
        self.assertEqual(result["result"]["answer"], "外部の成果")

    def test_t13_workflow_send_gate_and_muse_fallback(self):
        profile = codex_profile(on_unavailable="fallback")
        profile["connections"]["two"] = {"adapter": "demo_two",
                                         "billing": "subscription_only"}
        profile["candidates"]["b"] = {"connection": "two",
                                      "model": "model-b"}
        profile["roles"]["design"]["alternatives"] = [
            {"target": "b", "effort": "high"}]
        calls = []

        def executor(spec, prompt):
            calls.append(spec["candidate_id"])
            return ExecutorResult(status="ok", answer="x", sent=True)

        wf = StageWorkflow(profile, executors={"a": executor, "b": executor},
                           runtime={"a": "ready", "b": "ready"},
                           send_approved=set())
        result = wf.run_stage("design", "x", job_id="job-1")
        self.assertEqual((result["status"], result["reason_code"]),
                         ("held", "send_not_approved"))
        self.assertEqual(calls, [])  # fallback 先も呼ばれない

        profile["roles"]["design"] = {
            "mode": "manual", "target": "a", "effort": "high",
            "on_unavailable": "muse"}
        wf = StageWorkflow(profile, executors={"a": executor},
                           runtime={"a": "ready"}, send_approved=set())
        result = wf.run_stage("design", "x", job_id="job-1")
        self.assertEqual(result["reason_code"], "pending_host")
        self.assertEqual(calls, [])

    def test_t14_billing_null_is_not_recommended_and_holds(self):
        profile = codex_profile(billing=None)
        profile["roles"]["design"] = {"mode": "muse_recommended",
                                      "target": None, "effort": None,
                                      "on_unavailable": "ask"}
        chosen = {r["candidate_id"] for r in recommend(profile)}
        self.assertNotIn("a", chosen)
        profile["roles"]["design"] = {"mode": "manual", "target": "a",
                                      "effort": "high",
                                      "on_unavailable": "ask"}
        wf = StageWorkflow(profile, executors={"a": lambda s, p: "x"},
                           runtime={"a": "ready"},
                           send_approved={"codex"})
        result = wf.run_stage("design", "x", job_id="job-1")
        self.assertEqual(result["reason_code"], "billing_unknown")

    def test_billing_change_invalidates_consent(self):
        probe_calls = []
        registry = self._registry_with_probe(probe_calls)
        self._detect_and_apply(registry)
        self.op("consent", {}, host_consent=["auth_check:codex",
                                             "send:codex"])
        changed = codex_profile(billing="metered")
        result, code = self.op("apply", {"profile": changed,
                                         "expected_revision": 1})
        self.assertEqual(code, 0, result)
        result, _ = self.op("consent", {})
        self.assertEqual(result["grants"], [])


class MuseFirstClassTest(DiscoveryTestBase):
    def test_t16_choices_start_with_muse(self):
        result, code = self.op("show", {})
        self.assertEqual(code, 0)
        first = result["choices"][0]
        self.assertEqual(first["id"], "@muse")
        self.assertEqual(first["status"], "ready_host")
        self.assertFalse(first["needs_connection"])
        self.assertEqual([c["id"] for c in result["choices"]],
                         ["@muse", "chatgpt", "claude", "google",
                          "other", "later"])
        self.assertEqual(result["detection"]["state"], "nothing_selected")

    def test_show_asks_probe_consent_for_selected_family(self):
        self.save_draft()
        result, _ = self.op("show", {})
        self.assertEqual(result["detection"]["state"], "not_probed")
        self.assertEqual(result["detection"]["needs_consent"], "local_probe")
        self.assertIn("起動・ログイン・通信はしない",
                      result["detection"]["question"])

    def test_t17_muse_only_recommendation_effort_null(self):
        profile = {"muse": {"enabled": True}, "connections": {},
                   "candidates": {}, "roles": {}}
        recs = recommend(profile)
        self.assertEqual([r["candidate_id"] for r in recs],
                         [MUSE_TARGET] * 3)
        self.assertTrue(all(r["effort"] is None for r in recs))
        self.assertTrue(all(r["provisional"] for r in recs))
        result, code = self.op("recommend", {"profile": profile})
        self.assertEqual(code, 0, result)
        self.assertEqual(result["recommendation"][0]["candidate_id"],
                         MUSE_TARGET)

    def test_t18_economy_muse_first_balanced_external_first(self):
        profile = codex_profile()
        profile["roles"] = {}
        profile["preference"] = "economy"
        self.assertEqual(recommend(profile)[0]["candidate_id"], MUSE_TARGET)
        profile["preference"] = "balanced"
        self.assertEqual(recommend(profile)[0]["candidate_id"], "a")
        # 手動固定は推奨で変わらない
        profile = codex_profile()
        profile["preference"] = "economy"
        recs = recommend(profile)
        self.assertEqual(recs, [])  # 全工程手動固定

    def test_t19_disabled_muse_never_recommended(self):
        profile = codex_profile()
        profile["muse"] = {"enabled": False, "identity": None}
        profile["muse_only"] = False
        profile["preference"] = "custom"
        profile["custom_order"] = [MUSE_TARGET, "a"]
        profile["roles"] = {}
        chosen = {r["candidate_id"] for r in recommend(profile)}
        self.assertEqual(chosen, {"a"})
        with self.assertRaises(ProfileError):
            validate_recommendation(profile, [{
                "role": "design", "candidate_id": MUSE_TARGET,
                "effort": None}])

    def test_t20_same_model_identity(self):
        profile = codex_profile()
        self.assertIsNone(same_model(profile, MUSE_TARGET, "a"))
        profile["muse"]["identity"] = "model-a"
        self.assertIs(same_model(profile, MUSE_TARGET, "a"), True)
        profile["muse"]["identity"] = "model-z"
        self.assertIs(same_model(profile, MUSE_TARGET, "a"), False)

    def test_t20_distinct_reviewer_with_muse(self):
        for identity, expected in ((None, "reviewer_identity_unknown"),
                                   ("model-a", "reviewer_not_distinct"),
                                   ("model-z", "pending_host")):
            with self.subTest(identity=identity):
                profile = codex_profile()
                profile["require_distinct_reviewer"] = True
                profile["muse"]["identity"] = identity
                profile["roles"]["implementation"] = {
                    "mode": "manual", "target": "a", "effort": "medium",
                    "on_unavailable": "ask"}
                profile["roles"]["review"] = {
                    "mode": "manual", "target": MUSE_TARGET,
                    "effort": None, "on_unavailable": "ask"}
                wf = StageWorkflow(profile, executors={},
                                   runtime={"a": "ready"},
                                   send_approved={"codex"})
                wf.set_implementation_actual("a", job_id="job-1")
                result = wf.run_stage("review", "差分", job_id="job-1")
                self.assertEqual(result["reason_code"], expected)

    def test_t21_plan_ready_for_all_muse(self):
        self.apply(muse_only_profile())
        result, code = self.op("plan", {})
        self.assertEqual((code, result["reason_code"]), (0, "plan_ready"))
        for role in ("design", "implementation", "review"):
            self.assertEqual(
                result["plan"]["roles"][role]["executor_kind"], "host")
            self.assertIsNone(result["plan"]["roles"][role]["effort"])

    def test_t21_plan_held_while_external_unverified(self):
        self.apply(codex_profile())
        result, code = self.op("plan", {})
        self.assertEqual((code, result["reason_code"]), (3, "unverified"))
        self.assertEqual(
            result["plan"]["roles"]["design"]["executor_kind"], "external")
        self.assertEqual(
            result["plan"]["roles"]["implementation"]["executor_kind"],
            "host")

    def test_t22_t23_pending_host_handoff_and_resume_by_request_id(self):
        self.apply(muse_only_profile())
        result, code = self.op(
            "run-stage", {"role": "design", "prompt": "秘密の設計依頼",
                          "job_id": "job-1"})
        self.assertEqual((code, result["reason_code"]),
                         (3, "pending_host"))
        handoff = result["handoff"]
        self.assertEqual(handoff["kind"], "host")
        self.assertTrue(handoff["effort_is_advisory"])
        self.assertEqual(handoff["complete_with"], "resume")
        self.assertIn("muse_performs_stage_now", result["next_actions"])
        request_id = handoff["request_id"]
        store = ProfileStore(self.root, "default")
        pending_text = store.pending_path.read_text(encoding="utf-8")
        self.assertNotIn("秘密の設計依頼", pending_text)  # 本文は保存しない
        self.assertEqual(oct(os.stat(store.pending_path).st_mode)[-3:],
                         "600")
        # 別ジョブの結果は受け取らず、消費もしない
        result, code = self.op(
            "resume", {"request_id": request_id, "answer": "別人の結果",
                       "job_id": "job-2"})
        self.assertEqual((code, result["reason_code"]),
                         (3, "request_mismatch"))
        # request_id と回答だけで再開できる (プロンプト再送なし)
        result, code = self.op(
            "resume", {"request_id": request_id, "answer": "設計案",
                       "job_id": "job-1"})
        self.assertEqual((code, result["status"]), (0, "ok"))
        self.assertEqual(result["result"]["actual_target"], MUSE_TARGET)
        # 二重受領はプロセスをまたいでも拒否
        result, code = self.op(
            "resume", {"request_id": request_id, "answer": "設計案",
                       "job_id": "job-1"})
        self.assertEqual((code, result["reason_code"]),
                         (3, "duplicate_result"))

    def test_pending_request_expires_after_24h(self):
        self.apply(muse_only_profile())
        result, _ = self.op(
            "run-stage", {"role": "design", "prompt": "設計して",
                          "job_id": "job-1"})
        request_id = result["handoff"]["request_id"]
        result, code = self.op(
            "resume", {"request_id": request_id, "answer": "遅い結果",
                       "job_id": "job-1"}, now=NOW + 25 * 60 * 60)
        self.assertEqual((code, result["reason_code"]),
                         (3, "request_expired"))

    def test_t24_old_profile_without_muse_block_loads(self):
        profile = muse_only_profile()
        del profile["muse_only"]
        validated = validate_profile(profile)
        self.assertEqual(validated["muse"],
                         {"enabled": False, "identity": None})
        self.assertEqual(validated["connections"], {})


class ExportImportTest(DiscoveryTestBase):
    def test_t15_import_clears_local_state_and_export_excludes_it(self):
        self.fake.install("codex")
        self.save_draft()
        self.op("detect", {}, host_consent=["local_probe:chatgpt"])
        self.apply(codex_profile())
        self.op("consent", {}, host_consent=["auth_check:codex"])
        self.op("run-stage", {"role": "implementation",
                              "prompt": "実装して", "job_id": "job-1"})
        store = ProfileStore(self.root, "default")
        store.save_runtime({"candidates": {"a": "ready"}})
        store.save_pending({"requests": {}})  # 工程順の厳格化で run-stage は書かない
        for path in store.local_state_paths.values():
            self.assertTrue(path.exists(), path)

        result, code = self.op("export", {})
        self.assertEqual(code, 0)
        exported = result["export"]
        self.assertIn("muse", exported)  # muse ブロックは持ち出す
        text = json.dumps(exported)
        for forbidden in ("consent", "discovery", "pending", "runtime",
                          "realpath", "sha256", str(self.bindir)):
            self.assertNotIn(forbidden, text)

        with tempfile.TemporaryDirectory() as other:
            result, code = model_setup.run_operation(
                "import", {"profile": exported}, root=other, now=NOW,
                path_env=self.path_env)
            self.assertEqual(code, 0, result)
            other_store = ProfileStore(other, "default")
            for path in other_store.local_state_paths.values():
                self.assertFalse(path.exists(), path)
            # origin=detected でも検出状態は引き継がず not_probed
            result, _ = model_setup.run_operation(
                "show", {}, root=other, now=NOW, path_env=self.path_env)
            self.assertEqual(result["detection"]["state"], "not_probed")

    def test_t25_public_extraction_excludes_state_files(self):
        with tempfile.TemporaryDirectory() as src_dir, \
                tempfile.TemporaryDirectory() as out_dir:
            src = Path(src_dir)
            for rel in ("README.md",
                        "private/ai/default/profile.local.json",
                        "private/ai/default/discovery.local.json",
                        "private/ai/default/consent.local.json",
                        "private/ai/default/pending.local.json",
                        "private/ai/default/runtime.local.json"):
                path = src / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("placeholder\n", encoding="utf-8")
            result = extract_clean(src, Path(out_dir) / "clean")
            kept = {f["path"] for f in result.files}
            self.assertIn("README.md", kept)
            self.assertFalse(any(p.startswith("private/") for p in kept))


class ExtraGateTest(DiscoveryTestBase):
    def test_needs_auth_tells_user_to_login_themselves(self):
        probe_calls = []
        registry = AdapterRegistry()
        registry.register(
            "codex", family="chatgpt", executables=("codex",),
            status_probe=lambda rp, cid, prof: {"status": "needs_auth"})
        self.fake.install("codex")
        self.save_draft()
        self.op("detect", {}, registry=registry,
                host_consent=["local_probe:chatgpt"])
        self.apply(codex_profile())
        result, code = self.op(
            "verify", {"connection_id": "codex"}, registry=registry,
            host_consent=["auth_check:codex"])
        self.assertEqual((code, result["reason_code"]), (3, "needs_auth"))
        self.assertIn("user_authenticates_themselves",
                      result["next_actions"])
        self.assertFalse(self.fake.marker.exists())

    def test_recommend_offers_enable_muse_when_no_eligible(self):
        profile = codex_profile(billing=None)
        profile["muse"] = {"enabled": False, "identity": None}
        profile["roles"] = {
            role: {"mode": "muse_recommended", "target": None,
                   "effort": None, "on_unavailable": "ask"}
            for role in ("design", "implementation", "review")}
        result, code = self.op("recommend", {"profile": profile})
        self.assertEqual(code, 3)
        self.assertIn("offer_enable_muse", result["next_actions"])

    def test_binary_changed_falls_back_before_sending(self):
        profile = codex_profile(on_unavailable="fallback")
        profile["connections"]["two"] = {"adapter": "demo_two",
                                         "billing": "subscription_only"}
        profile["candidates"]["b"] = {"connection": "two",
                                      "model": "model-b"}
        profile["roles"]["design"]["alternatives"] = [
            {"target": "b", "effort": "high"}]
        calls = []
        wf = StageWorkflow(
            profile,
            executors={"a": lambda s, p: calls.append("a") or "x",
                       "b": lambda s, p: calls.append("b") or "y"},
            runtime={"a": "ready", "b": "ready"},
            send_approved={"codex", "two"},
            identity_check=lambda cid: False if cid == "a" else True,
            journal=__import__("agent_large.airoute.journal",
                               fromlist=["OperationJournal"]).OperationJournal(
                self.root / "j-bin.json"))
        result = wf.run_stage("design", "x", job_id="job-1")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["actual_target"], "b")
        self.assertEqual(calls, ["b"])  # 変わった実行ファイルへは送らない

    def test_unknown_result_never_goes_to_muse(self):
        from agent_large.airoute import UnknownResultError
        from agent_large.airoute.journal import OperationJournal
        profile = codex_profile(on_unavailable="muse")

        def boom(spec, prompt):
            raise UnknownResultError()

        wf = StageWorkflow(profile, executors={"a": boom},
                           runtime={"a": "ready"},
                           send_approved={"codex"},
                           journal=OperationJournal(self.root / "j-muse.json"))
        result = wf.run_stage("design", "x", job_id="job-1")
        self.assertEqual(result["reason_code"], "unknown_result")
        self.assertNotIn("handoff", result)

    def test_cli_subprocess_detect_and_plan(self):
        import subprocess
        import sys
        self.fake.install("codex")
        self.save_draft()
        env = dict(os.environ, PATH=f"{self.bindir}:/usr/bin:/bin")
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "model_setup.py"),
             "detect", "--json", "--root", str(self.root),
             "--scope", "default",
             "--host-consent", "local_probe:chatgpt"],
            input="{}", text=True, capture_output=True, cwd=ROOT, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertTrue(out["detection"]["entries"]["codex"]["found"])
        self.assertNotIn(str(self.bindir), proc.stdout)
        self.assertFalse(self.fake.marker.exists())


if __name__ == "__main__":
    unittest.main()
