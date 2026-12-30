"""モデル選択の受入試験 (設計書 §7 のうち設定・推奨・保存・入口)。

外部AIのCLI・認証情報がない一時環境で開始し、実通信・実導入は一切しない。
偽の接続・モデル (demo_one / model-a 等) だけを使う。
対応: 01(軽く) 02 03 04 05 07 09 13 14 15 16 と model_setup.py の契約。
"""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_large.airoute import (
    MUSE_TARGET, ProfileError, ProfileStore, RevisionConflict,
    apply_recommendation, execution_plan, policy_from_dict, recommend,
    same_model, to_routing_policy_dict, validate_profile,
    validate_recommendation,
)
from agent_large.publish import extract_clean

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "model_setup.py"


def design_profile():
    """設計書 §4.1 の保存例 (架空の接続・モデル)。"""
    return {
        "schema_version": 1,
        "revision": 0,
        "preference": "balanced",
        "allow_metered": False,
        "require_distinct_reviewer": False,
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
                       "effort": "high", "reason": "本人が設計候補の先頭に指定",
                       "on_unavailable": "ask"},
            "implementation": {"mode": "manual", "target": "b",
                               "effort": "medium", "on_unavailable": "wait"},
            "review": {"mode": "manual", "target": "a", "effort": "high",
                       "on_unavailable": "ask"},
        },
    }


def muse_only_profile():
    return {
        "schema_version": 1, "revision": 0, "preference": "balanced",
        "allow_metered": False, "require_distinct_reviewer": False,
        "muse_only": True, "connections": {}, "candidates": {},
        "roles": {role: {"mode": "manual", "target": MUSE_TARGET,
                         "effort": None, "on_unavailable": "ask"}
                  for role in ("design", "implementation", "review")},
    }


def run_cli(root, operation, payload=None, scope="default", raw=None,
            extra_args=()):
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), operation, "--json",
         "--root", str(root), "--scope", scope, *extra_args],
        input=raw if raw is not None else json.dumps(payload or {}),
        text=True, capture_output=True, cwd=ROOT)
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"stdoutはJSON1件のはず: {proc.stdout!r} {proc.stderr!r}"
    return proc.returncode, json.loads(lines[0])


def all_keys(value):
    keys = set()
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key).lower())
            keys |= all_keys(item)
    elif isinstance(value, list):
        for item in value:
            keys |= all_keys(item)
    return keys


class SetupAndMuseOnlyTest(unittest.TestCase):
    def test_01_setup_script_does_not_touch_model_selection(self):
        # 本体導入の冪等性そのものは既存テストに委ね、ここでは
        # setup が外部AI探索・モデル選択を始めないことだけ軽く見る。
        source = (ROOT / "scripts" / "setup_muse.py").read_text(
            encoding="utf-8")
        self.assertNotIn("model_setup", source)
        self.assertNotIn("airoute.profile", source)
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "setup_muse.py"),
             "--help"], text=True, capture_output=True, cwd=ROOT)
        self.assertEqual(proc.returncode, 0)

    def test_02_muse_only_saved_and_stage_held_pending_host(self):
        with tempfile.TemporaryDirectory() as root:
            code, out = run_cli(root, "apply",
                                {"profile": muse_only_profile(),
                                 "expected_revision": 0})
            self.assertEqual((code, out["status"]), (0, "ok"))
            self.assertEqual(out["roles"]["design"]["target"], MUSE_TARGET)

            code, out = run_cli(root, "run-stage",
                                {"role": "design", "prompt": "設計して",
                                 "job_id": "job-1"})
            self.assertEqual(code, 3)  # 保留は成功と区別する
            self.assertEqual(out["status"], "held")
            self.assertEqual(out["reason_code"], "pending_host")
            request_id = out["result"]["request"]["request_id"]

            code, out = run_cli(root, "resume",
                                {"role": "design", "prompt": "設計して",
                                 "job_id": "job-1",
                                 "request_id": request_id,
                                 "answer": "設計案"})
            self.assertEqual((code, out["status"]), (0, "ok"))
            self.assertEqual(out["result"]["actual_target"], MUSE_TARGET)

    def test_03_service_name_only_draft_invents_no_model(self):
        draft = {
            "schema_version": 1, "revision": 0, "preference": "balanced",
            "allow_metered": False, "require_distinct_reviewer": False,
            "connections": {"chatgpt": {"adapter": "unregistered",
                                        "billing": "unknown",
                                        "label": "ChatGPT"}},
            "candidates": {}, "roles": {},
        }
        validated = validate_profile(draft, allow_incomplete=True)
        self.assertEqual(validated["candidates"], {})
        self.assertEqual(recommend(validated), [])  # 架空モデルを補完しない
        with self.assertRaises(ProfileError):
            validate_profile(draft)  # 確定には必須3工程が要る

        with tempfile.TemporaryDirectory() as root:
            store = ProfileStore(root, "default")
            store.save_draft(draft, expected_revision=0)
            self.assertEqual(store.load_draft()["connections"]["chatgpt"]
                             ["label"], "ChatGPT")  # 下書きから再開可能
            code, out = run_cli(root, "preview", {"profile": draft})
            self.assertEqual(code, 0)
            self.assertFalse(out["complete"])
            code, out = run_cli(root, "recommend", {"profile": draft})
            self.assertEqual((code, out["reason_code"]),
                             (3, "no_candidates"))


class RecommendationTest(unittest.TestCase):
    def test_04_manual_fixed_roles_are_never_reproposed(self):
        profile = design_profile()  # 実装B・レビューAが手動固定
        recs = recommend(profile)
        self.assertEqual([r["role"] for r in recs], ["design"])
        applied = apply_recommendation(profile, recs)
        self.assertEqual(applied["roles"]["implementation"]["target"], "b")
        self.assertEqual(applied["roles"]["review"]["target"], "a")
        self.assertEqual(profile["roles"]["design"]["target"], "a")

        # レビューを推奨に戻せば差分に出る。手動固定し直せば消える。
        profile["roles"]["review"] = {"mode": "muse_recommended",
                                      "target": "b", "effort": "high",
                                      "on_unavailable": "ask"}
        self.assertIn("review", [r["role"] for r in recommend(profile)])
        profile["roles"]["review"] = {"mode": "manual", "target": "a",
                                      "effort": "high",
                                      "on_unavailable": "ask"}
        self.assertNotIn("review", [r["role"] for r in recommend(profile)])

    def test_04_recommend_does_not_change_saved_profile(self):
        with tempfile.TemporaryDirectory() as root:
            code, saved = run_cli(root, "apply",
                                  {"profile": design_profile(),
                                   "expected_revision": 0})
            self.assertEqual(code, 0)
            code, out = run_cli(root, "recommend", {})
            self.assertEqual(code, 0)
            self.assertTrue(out["provisional"])  # 未確認候補は「仮」
            code, shown = run_cli(root, "show", {})
            self.assertEqual(shown["revision"], saved["revision"])

    def test_05_invalid_recommendations_are_rejected(self):
        profile = design_profile()
        profile["connections"]["three"] = {"adapter": "demo_three",
                                           "billing": "metered"}
        profile["candidates"]["c"] = {"connection": "three",
                                      "model": "model-c"}
        before = copy.deepcopy(profile)
        bad_recs = {
            "candidate_outside": [{"role": "design",
                                   "candidate_id": "ghost",
                                   "effort": "high"}],
            "metered_not_allowed": [{"role": "design", "candidate_id": "c",
                                     "effort": "high"}],
            "manual_fixed_change": [{"role": "implementation",
                                     "candidate_id": "a",
                                     "effort": "medium"}],
            "unsupported_effort": [{"role": "design", "candidate_id": "a",
                                    "effort": "turbo"}],
            "unknown_role": [{"role": "judge", "candidate_id": "a",
                              "effort": "high"}],
        }
        for name, recs in bad_recs.items():
            with self.subTest(name=name):
                with self.assertRaises(ProfileError):
                    validate_recommendation(profile, recs)
                with self.assertRaises(ProfileError):
                    apply_recommendation(profile, recs)
        self.assertEqual(profile, before)  # 元の設定を保持

    def test_05_cli_apply_invalid_recommendation_keeps_revision(self):
        with tempfile.TemporaryDirectory() as root:
            _, saved = run_cli(root, "apply",
                               {"profile": design_profile(),
                                "expected_revision": 0})
            code, out = run_cli(
                root, "apply",
                {"recommendation": [{"role": "design",
                                     "candidate_id": "ghost",
                                     "effort": "high"}],
                 "expected_revision": saved["revision"]})
            self.assertEqual(code, 2)
            _, shown = run_cli(root, "show", {})
            self.assertEqual(shown["revision"], saved["revision"])

    def test_review_recommendation_prefers_distinct_model(self):
        profile = design_profile()
        profile["roles"]["design"] = {"mode": "manual", "target": "a",
                                      "effort": "high",
                                      "on_unavailable": "ask"}
        profile["roles"]["review"] = {"mode": "muse_recommended",
                                      "target": "b", "effort": "high",
                                      "on_unavailable": "ask"}
        recs = {r["role"]: r for r in recommend(profile)}
        self.assertEqual(recs["review"]["candidate_id"], "a")  # 実装Bと別
        self.assertTrue(recs["review"]["provisional"])

    def test_billing_unknown_candidate_is_not_recommended(self):
        profile = design_profile()
        profile["connections"]["one"]["billing"] = "unknown"
        profile["roles"]["review"] = {"mode": "muse_recommended",
                                      "target": "b", "effort": "high",
                                      "on_unavailable": "ask"}
        chosen = {r["candidate_id"] for r in recommend(profile)}
        self.assertNotIn("a", chosen)
        plan = execution_plan(profile, ready={"a", "b"})
        reasons = {u["role"]: u["reason"] for u in plan["unavailable"]}
        self.assertEqual(reasons["design"], "billing_unknown")
        with tempfile.TemporaryDirectory() as root:
            run_cli(root, "apply", {"profile": profile,
                                    "expected_revision": 0})
            code, out = run_cli(root, "recommend", {})
            # 課金不明の候補aは選ばれず、設計・レビューともbが仮提案される
            self.assertEqual(code, 0)
            self.assertEqual(
                [(r["role"], r["candidate_id"])
                 for r in out["recommendation"]],
                [("design", "b"), ("review", "b")])


class PlanConversionTest(unittest.TestCase):
    def test_06_routing_policy_dict_matches_design_example(self):
        policy_dict = to_routing_policy_dict(design_profile(),
                                             ready={"a", "b"})
        self.assertEqual(policy_dict["version"], 2)
        self.assertEqual(policy_dict["judge_chain_order"], [])
        self.assertEqual(policy_dict["models"]["a_high"],
                         {"cli": "demo_one", "model": "model-a",
                          "effort": "high", "quota_group": "one"})
        self.assertEqual(policy_dict["models"]["b_medium"],
                         {"cli": "demo_two", "model": "model-b",
                          "effort": "medium", "quota_group": "two"})
        self.assertEqual(policy_dict["task_routes"]["design"],
                         {"chain": ["a_high"]})
        self.assertEqual(policy_dict["task_routes"]["implementation"],
                         {"chain": ["b_medium"]})
        self.assertEqual(policy_dict["task_routes"]["review"],
                         {"chain": ["a_high"]})
        policy = policy_from_dict(policy_dict)  # 現行検証を通る
        self.assertEqual(policy.chain_for("review"), ("a_high",))
        # 例示モデルを混ぜない
        self.assertNotIn("tier1", policy_dict["models"])

    def test_07_effort_null_is_kept_as_unspecified_in_plan(self):
        profile = design_profile()
        profile["roles"]["design"]["effort"] = None
        plan = execution_plan(profile, ready={"a", "b"})
        self.assertFalse(plan["roles"]["design"]["effort_specified"])
        self.assertTrue(plan["roles"]["implementation"]["effort_specified"])
        self.assertIn("a_none", plan["policy_dict"]["models"])
        # 思考量未指定は medium に変換しない (Astra P0-04)
        self.assertIsNone(plan["policy_dict"]["models"]["a_none"]["effort"])
        self.assertIsNone(plan["roles"]["design"]["effort"])
        policy = policy_from_dict(plan["policy_dict"])
        self.assertIsNone(policy.models["a_none"].effort)

    def test_07_one_model_per_role_efforts_share_connection(self):
        profile = design_profile()
        for role, effort in (("design", "high"),
                             ("implementation", "medium"),
                             ("review", None)):
            profile["roles"][role] = {"mode": "manual", "target": "a",
                                      "effort": effort,
                                      "on_unavailable": "ask"}
        plan = execution_plan(profile, ready={"a"})
        models = plan["policy_dict"]["models"]
        self.assertEqual({m["model"] for m in models.values()}, {"model-a"})
        self.assertEqual({m["cli"] for m in models.values()}, {"demo_one"})
        self.assertEqual(len(models), 3)  # 接続+モデル+思考量が主キー

    def test_muse_only_has_no_routing_policy(self):
        plan = execution_plan(muse_only_profile(), ready=set())
        self.assertIsNone(plan["policy_dict"])
        self.assertEqual(sorted(plan["muse_roles"]),
                         ["design", "implementation", "review"])
        self.assertIsNone(to_routing_policy_dict(muse_only_profile()))

    def test_unready_candidates_are_excluded_from_policy(self):
        plan = execution_plan(design_profile(), ready=set())
        self.assertIsNone(plan["policy_dict"])
        self.assertEqual({u["reason"] for u in plan["unavailable"]},
                         {"not_ready"})

    def test_same_model_alias_and_unknown_identity(self):
        profile = design_profile()
        profile["candidates"]["a_alias"] = {
            "connection": "one", "model": "model-a",
            "aliases": ["model-a-pro"]}
        profile["candidates"]["a_elsewhere"] = {
            "connection": "two", "model": "model-a"}
        self.assertIs(same_model(profile, "a", "a_alias"), True)
        self.assertIs(same_model(profile, "a", "b"), False)
        self.assertIsNone(same_model(profile, "a", "a_elsewhere"))
        self.assertIs(same_model(profile, MUSE_TARGET, MUSE_TARGET), True)
        # muse.identity 未設定では外部候補との同一性は不明 (None)
        self.assertIsNone(same_model(profile, MUSE_TARGET, "a"))

    def test_distinct_reviewer_required_rejects_same_model_profile(self):
        profile = design_profile()
        profile["require_distinct_reviewer"] = True
        profile["candidates"]["b_alias"] = {"connection": "two",
                                            "model": "model-b"}
        profile["roles"]["review"]["target"] = "b_alias"
        with self.assertRaises(ProfileError):
            validate_profile(profile)


class CliContractTest(unittest.TestCase):
    def test_09_self_declared_approval_never_enables_external_run(self):
        with tempfile.TemporaryDirectory() as root:
            run_cli(root, "apply", {"profile": design_profile(),
                                    "expected_revision": 0})
            code, out = run_cli(root, "run-stage",
                                {"role": "implementation", "prompt": "x",
                                 "job_id": "j1", "approved": True,
                                 "ready": True, "verified": True,
                                 "allow_external": True})
            self.assertEqual(code, 3)
            self.assertEqual(out["status"], "held")
            self.assertNotEqual(out["result"]["status"], "ok")

    def test_09_unknown_role_and_override_outside_candidates(self):
        with tempfile.TemporaryDirectory() as root:
            run_cli(root, "apply", {"profile": design_profile(),
                                    "expected_revision": 0})
            code, out = run_cli(root, "run-stage",
                                {"role": "judge_chain", "prompt": "x",
                                 "job_id": "j1"})
            self.assertEqual((code, out["reason_code"]),
                             (2, "unknown_role"))
            code, out = run_cli(root, "run-stage",
                                {"role": "review", "prompt": "x",
                                 "job_id": "j1",
                                 "override": {"target": "ghost"}})
            self.assertEqual((code, out["reason_code"]),
                             (2, "candidate_not_allowed"))

    def test_prepare_is_plan_only_and_verify_is_unverified(self):
        with tempfile.TemporaryDirectory() as root:
            run_cli(root, "apply", {"profile": design_profile(),
                                    "expected_revision": 0})
            before = sorted(str(p.relative_to(root))
                            for p in Path(root).rglob("*"))
            code, out = run_cli(root, "prepare",
                                {"connection_id": "one"})
            self.assertEqual(code, 3)
            self.assertEqual(out["reason_code"], "prepare_plan_only")
            self.assertTrue(out["plan"]["plan_only"])
            # auth_check 許可なしでは状態確認を起動しない
            code, out = run_cli(root, "verify", {"connection_id": "one"})
            self.assertEqual((code, out["reason_code"]),
                             (3, "auth_check_not_approved"))
            # 許可があっても未登録アダプターは unverified のまま
            code, out = run_cli(
                root, "verify", {"connection_id": "one"},
                extra_args=("--host-consent", "auth_check:one"))
            self.assertEqual((code, out["reason_code"]), (3, "unverified"))
            code, out = run_cli(root, "prepare", {})
            self.assertEqual(code, 2)  # 接続ID必須
            after = sorted(str(p.relative_to(root))
                           for p in Path(root).rglob("*"))
            # prepare と許可なし verify は探索・導入・記録なし。
            # 増えてよいのは argv 許可の記録 (consent) だけ。
            self.assertEqual(
                [p for p in after if "consent" not in p], before)

    def test_plan_is_held_while_unverified(self):
        with tempfile.TemporaryDirectory() as root:
            run_cli(root, "apply", {"profile": design_profile(),
                                    "expected_revision": 0})
            code, out = run_cli(root, "plan", {"ready": ["a", "b"]})
            self.assertEqual((code, out["reason_code"]), (3, "unverified"))
            self.assertEqual(sorted(out["unverified_targets"]), ["a", "b"])

    def test_invalid_json_and_unconfigured_show(self):
        with tempfile.TemporaryDirectory() as root:
            code, out = run_cli(root, "show", raw="{not json")
            self.assertEqual((code, out["reason_code"]), (2, "invalid_json"))
            code, out = run_cli(root, "show", {})
            self.assertEqual((code, out["reason_code"]), (0, "unconfigured"))
            self.assertFalse(out["configured"])
            for field in ("status", "reason_code", "revision", "roles",
                          "next_actions"):
                self.assertIn(field, out)


class ScopeConflictExportTest(unittest.TestCase):
    def test_13_scopes_do_not_mix_and_disconnect_stops_one_side(self):
        with tempfile.TemporaryDirectory() as root:
            alice = design_profile()
            bob = design_profile()
            bob["candidates"]["a"]["model"] = "model-a-bob"
            store_a = ProfileStore(root, "alice")
            store_b = ProfileStore(root, "bob")
            saved_a = store_a.save(alice, expected_revision=0)
            store_b.save(bob, expected_revision=0)
            self.assertEqual(store_a.load()["candidates"]["a"]["model"],
                             "model-a")
            self.assertEqual(store_b.load()["candidates"]["a"]["model"],
                             "model-a-bob")
            code, out = run_cli(root, "show", {}, scope="bob")
            self.assertEqual(code, 0)

            # 片方だけ接続を止めても、もう片方は影響を受けない
            stopped = store_a.load()
            stopped["connections"]["one"]["enabled"] = False
            store_a.save(stopped, expected_revision=saved_a["revision"])
            plan_a = execution_plan(store_a.load(), ready={"a", "b"})
            self.assertIn("disabled",
                          {u["reason"] for u in plan_a["unavailable"]})
            plan_b = execution_plan(store_b.load(), ready={"a", "b"})
            self.assertEqual(plan_b["unavailable"], [])
            code, out = run_cli(root, "run-stage",
                                {"role": "design", "prompt": "x",
                                 "job_id": "j1"}, scope="alice")
            self.assertEqual(code, 3)
            self.assertNotEqual(out["result"]["status"], "ok")

    def test_14_revision_conflict_and_corrupt_file_are_held(self):
        with tempfile.TemporaryDirectory() as root:
            store = ProfileStore(root, "default")
            saved = store.save(design_profile(), expected_revision=0)
            with self.assertRaises(RevisionConflict):
                store.save(design_profile(), expected_revision=0)
            code, out = run_cli(root, "apply",
                                {"profile": design_profile(),
                                 "expected_revision": 0})
            self.assertEqual((code, out["status"]), (4, "conflict"))
            self.assertEqual(out["revision"], saved["revision"])

            profile_path = (Path(root) / "private" / "ai" / "default"
                            / "profile.local.json")
            profile_path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ProfileError):
                store.load()
            code, out = run_cli(root, "show", {})
            self.assertEqual(code, 3)  # 上書きせず保留
            self.assertEqual(profile_path.read_text(encoding="utf-8"),
                             "{broken")  # 元データを残す

    def test_14_stale_recommendation_cannot_override_new_manual_fix(self):
        profile = design_profile()
        profile["roles"]["design"] = {"mode": "muse_recommended",
                                      "target": "a", "effort": "high",
                                      "on_unavailable": "ask"}
        stale = recommend(profile)
        profile["roles"]["design"] = {"mode": "manual", "target": "b",
                                      "effort": "high",
                                      "on_unavailable": "ask"}
        with self.assertRaises(ProfileError):
            apply_recommendation(profile, stale)
        self.assertEqual(profile["roles"]["design"]["target"], "b")

    def test_15_export_import_disables_metered_and_drops_secrets(self):
        profile = design_profile()
        profile["allow_metered"] = True
        profile["memo"] = "自由記述メモ"
        profile["connections"]["three"] = {"adapter": "demo_three",
                                           "billing": "metered"}
        profile["candidates"]["c"] = {"connection": "three",
                                      "model": "model-c"}
        with tempfile.TemporaryDirectory() as root, \
                tempfile.TemporaryDirectory() as other:
            store = ProfileStore(root, "default")
            store.save(profile, expected_revision=0)
            code, out = run_cli(root, "export", {})
            self.assertEqual(code, 0)
            exported = out["export"]
            self.assertFalse(exported["allow_metered"])
            keys = all_keys(exported)
            for forbidden in ("memo", "notes", "token", "password",
                              "ready", "approved", "runtime"):
                self.assertNotIn(forbidden, keys)

            code, out = run_cli(other, "import",
                                {"profile": exported, "preview_only": True})
            self.assertEqual(code, 0)
            self.assertIsNone(ProfileStore(other, "default").load())

            # 既存プロファイルがある場合の取込は expected_revision が必須 (受入14)
            code, out = run_cli(other, "import", {"profile": exported})
            self.assertEqual(code, 0)
            imported = ProfileStore(other, "default").load()
            self.assertFalse(imported["allow_metered"])  # 課金は再許可が要る
            self.assertEqual(imported["roles"]["implementation"]["target"],
                             "b")
            # 取り込み直後は未確認。旧VMのreadyは引き継がない
            code, out = run_cli(other, "run-stage",
                                {"role": "implementation", "prompt": "x",
                                 "job_id": "j1"})
            self.assertEqual(code, 3)
            self.assertNotEqual(out["result"]["status"], "ok")

    def test_16_public_extraction_excludes_private_profile(self):
        with tempfile.TemporaryDirectory() as src_dir, \
                tempfile.TemporaryDirectory() as out_dir:
            src = Path(src_dir)
            for rel in ("README.md", "scripts/model_setup.py",
                        "private/ai/default/profile.local.json",
                        "private/ai/default/draft.local.json",
                        "private/ai/default/runtime.local.json"):
                path = src / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("placeholder\n", encoding="utf-8")
            result = extract_clean(src, Path(out_dir) / "clean")
            kept = {f["path"] for f in result.files}
            self.assertIn("README.md", kept)
            self.assertIn("scripts/model_setup.py", kept)
            self.assertFalse(any(p.startswith("private/") for p in kept))


if __name__ == "__main__":
    unittest.main()
