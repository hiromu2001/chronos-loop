"""Chronos-Loop 再レビュー C1〜C5 の回帰テスト（bf96250 のレビュー指摘）。

C1 依存待ち子の朝報表示 / C2 複数親の確認依頼 / C3 fold順序の正規化と旧票移行 /
C4 質問のnull検査（部分実行なし）/ C5 廃止依頼の分離（履歴を壊さない）。
架空のローカルデータだけを使い、ネットワーク・外部実行はしない。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_large import local_loop as loop
from agent_large.contracts.input_version import spec_hash
from agent_large.kernel import Ledger

REPO = Path(__file__).resolve().parents[1]
DEFAULT_QUESTION = "比較結果を確認して次の進め方を決めてください"


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path: Path, value) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        loop.init_root(self.root, "research")
        self.goals = self.root / "private/goals.json"
        self.data = self.root / "private/inbox/exp-001.json"
        self.dash = self.root / "private/reports/dashboard.json"
        self.morning = self.root / "private/reports/digest-morning.md"

    # --- 補助 ---------------------------------------------------------
    def steps(self):
        j = _load(self.goals)
        return j, j["goals"][0]["steps"]

    def add_input(self, name: str, experiment_id: str, tweak: float = 0.0):
        d = _load(self.data)
        d["experiment_id"] = experiment_id
        d["folds"][0]["candidate"] = round(d["folds"][0]["candidate"] + tweak, 6)
        _save(self.data.with_name(f"{name}.json"), d)

    def compare_step(self, step_id: str, deps=(), input_name=None):
        return {"step_id": step_id, "handler": "experiment_compare",
                "input_ref": f"private/inbox/{input_name or step_id}.json",
                "expected_fold_ids": ["f1", "f2", "f3"],
                "depends_on": list(deps)}

    def chain(self, length: int):
        """A -> B -> C ... （入力はそれぞれ別）。確認工程は外す。"""
        j, steps = self.steps()
        a = steps[0]
        chain = [a]
        names = ["compare", "second", "third"]
        for i in range(1, length):
            self.add_input(names[i], f"{names[i]}-exp", tweak=0.01 * i)
            chain.append(self.compare_step(names[i], [names[i - 1]]))
        steps[:] = chain
        _save(self.goals, j)

    def go(self, **kw):
        return loop.run_once(self.root, **kw)

    def dashboard(self):
        return _load(self.dash)

    def night_titles(self):
        return [r["title"] for r in self.dashboard()["overview"]["night_results"]]

    def ledger(self):
        return Ledger(str(self.root / "private/ledger.sqlite"))

    def review_tasks(self):
        return [t for t in self.ledger().list_tasks()
                if t["payload"].get("handler") == "user_review"]

    def answer(self, review_id, input_version):
        from agent_large.airoute.execgate import mark_local
        from agent_large.kernel import TwoPhaseRunner
        ledger = self.ledger()
        ledger.transition(review_id, "ready")
        ledger.transition(review_id, "running")
        ev = self.root / "private/artifacts/answer.txt"
        ev.parent.mkdir(parents=True, exist_ok=True)
        ev.write_text("answered", encoding="utf-8")
        sha = hashlib.sha256(b"answered").hexdigest()
        pin = {"run_id": f"{review_id}@r1", "input_version": input_version,
               "spec_hash": "review-spec",
               "required": [{"path": str(ev), "kind": "text", "min_size": 1}]}
        lease = ledger.acquire_lease(review_id, "test-worker", 600)
        runner = TwoPhaseRunner(ledger)
        fn = mark_local(lambda: {"ok": True})
        runner.register_local_builtin("run", fn)
        runner.run(review_id, input_version, fn, lease=lease,
                   spec_hash="review-spec", local_only=True, pin=pin)
        ledger.transition(
            review_id, "done", lease=lease,
            evidence=[{"path": str(ev), "kind": "text", "verified": True,
                       "sha256": sha, "size": 8, "task_id": review_id,
                       "run_id": pin["run_id"], "attempt_no": 1,
                       "input_version": input_version,
                       "spec_hash": "review-spec"}])
        ledger.release_lease(lease)

    def break_first_input(self):
        d = _load(self.data)
        self._saved_folds = copy.deepcopy(d["folds"])
        d["folds"].pop()
        _save(self.data, d)

    def restore_first_input(self):
        d = _load(self.data)
        d["folds"] = self._saved_folds
        _save(self.data, d)


# ---------------------------------------------------------------- C1
class C1StaleChildTest(Base):
    def test_blocked_child_is_previous_result_not_current(self):
        self.chain(2)
        self.assertEqual(self.go()[1], 0)
        self.assertIn("実験 second-exp の比較", self.night_titles())
        self.break_first_input()
        result, code = self.go()
        self.assertEqual(code, 2)
        self.assertEqual(result["outcomes"][1]["outcome"], "waiting_dependency")
        self.assertEqual(result["executed"], 0)
        dash = self.dashboard()
        self.assertEqual(self.night_titles(), [])
        prev = dash["previous_results"]
        self.assertEqual([p["title"] for p in prev],
                         ["実験 second-exp の以前の結果"])
        self.assertEqual(prev[0]["status"], "not_current")
        self.assertIn("入力が不正", prev[0]["reason"])
        body = self.morning.read_text(encoding="utf-8")
        self.assertNotIn("second-exp の比較が完了しました", body)
        self.assertIn("現行成果ではない以前の結果", body)
        self.assertIn("入力が不正", body)
        # dry-run も同じ判定
        plan, pcode = loop.run_once(self.root, dry_run=True)
        self.assertEqual(plan["planned"][1]["action"], "waiting_dependency")

    def test_parent_recovery_restores_child_without_recompute(self):
        self.chain(2)
        self.go()
        self.break_first_input()
        self.go()
        self.restore_first_input()
        result, code = self.go()
        self.assertEqual((code, result["executed"]), (0, 0))
        self.assertEqual(result["needs_reconcile"], 0)
        self.assertIn("実験 second-exp の比較", self.night_titles())
        self.assertEqual(self.dashboard()["previous_results"], [])
        self.assertIn("second-exp の比較が完了しました",
                      self.morning.read_text(encoding="utf-8"))

    def test_three_stage_chain_blocks_everything_downstream(self):
        self.chain(3)
        self.assertEqual(self.go()[1], 0)
        self.assertEqual(len(self.night_titles()), 3)
        # 先頭(A)が無効 → B も C も現行成果ではない
        self.break_first_input()
        result, code = self.go()
        self.assertEqual(code, 2)
        self.assertEqual([o["outcome"] for o in result["outcomes"]],
                         ["invalid_input", "waiting_dependency",
                          "waiting_dependency"])
        self.assertIn("現在の親が無効", result["outcomes"][2]["reason"])
        self.assertEqual(self.night_titles(), [])
        self.assertEqual(len(self.dashboard()["previous_results"]), 2)
        self.restore_first_input()
        result, code = self.go()
        self.assertEqual((code, result["executed"]), (0, 0))
        self.assertEqual(len(self.night_titles()), 3)

    def test_invalid_middle_stage_blocks_only_downstream(self):
        self.chain(3)
        self.go()
        second = self.root / "private/inbox/second.json"
        d = _load(second)
        d["folds"].pop()
        _save(second, d)
        result, code = self.go()
        self.assertEqual(code, 2)
        self.assertEqual([o["outcome"] for o in result["outcomes"]],
                         ["already_done", "invalid_input",
                          "waiting_dependency"])
        self.assertEqual(self.night_titles(), ["実験 exp-001 の比較"])
        self.assertEqual([p["title"] for p in self.dashboard()["previous_results"]],
                         ["実験 third-exp の以前の結果"])


# ---------------------------------------------------------------- C2
class C2FanInReviewTest(Base):
    def fan_in(self):
        j, steps = self.steps()
        a, review = steps
        self.add_input("second", "second-exp", tweak=0.01)
        review["depends_on"] = [a["step_id"], "second"]
        steps[:] = [a, self.compare_step("second"), review]
        _save(self.goals, j)

    def test_one_review_only_after_all_parents_current(self):
        self.fan_in()
        first, code = self.go(max_steps=1)
        self.assertEqual((code, first["executed"], first["waiting_for_user"]),
                         (0, 1, 0))
        self.assertEqual(self.review_tasks(), [])
        both, code = self.go()
        self.assertEqual((code, both["waiting_for_user"]), (0, 1))
        again, code = self.go()
        self.assertEqual((code, again["executed"], again["waiting_for_user"]),
                         (0, 0, 1))
        reviews = self.review_tasks()
        self.assertEqual(len(reviews), 1)
        r = reviews[0]
        # 全親の集合・版が確認票に残る
        tid = {p["step"]["step_id"]: p["task_id"] for p in loop._plans(
            self.root, loop._load_goals(self.root))}
        self.assertEqual(set(r["depends_on"]), set(tid.values()))
        self.assertEqual({p["step_id"] for p in r["payload"]["parents"]},
                         {"compare", "second"})
        self.assertTrue(all(p["input_version"] for p in r["payload"]["parents"]))
        self.assertEqual(set(r["payload"]["experiment_ids"]),
                         {"exp-001", "second-exp"})

    def test_parent_completed_in_other_order(self):
        """後から完了した親が確認依頼を作る。順序に依存しない。"""
        self.fan_in()
        j, steps = self.steps()
        steps[0], steps[1] = steps[1], steps[0]  # second を先に
        steps[0]["depends_on"] = []
        _save(self.goals, j)
        self.go(max_steps=1)
        self.assertEqual(self.review_tasks(), [])
        result, _ = self.go()
        self.assertEqual(result["waiting_for_user"], 1)
        self.assertEqual(len(self.review_tasks()), 1)

    def test_invalidated_parent_suspends_request_without_new_request(self):
        self.fan_in()
        self.go()
        before = {t["task_id"] for t in self.ledger().list_tasks()}
        second = self.root / "private/inbox/second.json"
        saved = _load(second)
        bad = copy.deepcopy(saved)
        bad["folds"].pop()
        _save(second, bad)
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"]), (2, 0))
        st, _ = loop.status(self.root)
        self.assertEqual(st["waiting_for_user"], 0)
        # 入力が変わった親は別の版になるため、旧依頼は「置換済み」として外れる
        counts = st["review_requests"]
        self.assertEqual((counts["current"], counts["superseded"]), (0, 1))
        self.assertEqual(st["non_current_requests"][0]["status"], "superseded")
        self.assertNotIn("悪化したfoldのデータ構成を調べるか",
                         self.morning.read_text(encoding="utf-8"))
        self.assertEqual(self.dashboard()["overview"]["approval_count"], 0)
        # 親が戻れば同じ依頼が復帰し、増えない
        _save(second, saved)
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"], result["executed"]),
                         (0, 1, 0))
        after = {t["task_id"] for t in self.ledger().list_tasks()
                 if t["payload"].get("handler") == "user_review"}
        self.assertEqual(len(after), 1)
        self.assertTrue(after <= before)

    def test_parent_needing_reconcile_suspends_same_request(self):
        """版は同じまま親の成果物が壊れた場合は「保留」。直れば同じ依頼が戻る。"""
        self.fan_in()
        self.go()
        review_id = self.review_tasks()[0]["task_id"]
        artifact = next((self.root / "private/artifacts/second-exp").rglob(
            "comparison.json"))
        good = artifact.read_bytes()
        broken = _load(artifact)
        broken["candidate_mean"] = 123.0
        _save(artifact, broken)
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"]), (3, 0))
        st, _ = loop.status(self.root)
        row = st["non_current_requests"][0]
        self.assertEqual((row["task_id"], row["status"]),
                         (review_id, "suspended"))
        self.assertEqual(st["review_requests"]["suspended"], 1)
        artifact.write_bytes(good)
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"], result["executed"]),
                         (0, 1, 0))
        self.assertEqual(len(self.review_tasks()), 1)

    def test_single_parent_review_id_is_unchanged(self):
        """単一親の既存IDは従来形式のまま（既存台帳との互換）。"""
        result, _ = self.go()
        plans = loop._plans(self.root, loop._load_goals(self.root))
        self.assertEqual(result["outcomes"][0]["review_task_id"],
                         f"research-exp-001:review:"
                         f"{plans[0]['input_version'][:12]}")


# ---------------------------------------------------------------- C3
class C3FoldOrderTest(Base):
    def legacy_hash(self, order):
        return spec_hash({"handler": "experiment_compare",
                          "expected_fold_ids": order,
                          "aggregation": "mean_of_fold_scores"})

    def verification_file(self):
        return next((self.root / "private/artifacts").rglob("verification.json"))

    def make_legacy_ticket(self, order):
        """修正前の票（配列順を保持したspec_hash）を再現する。"""
        j, steps = self.steps()
        steps[0]["expected_fold_ids"] = list(order)
        _save(self.goals, j)
        self.assertEqual(self.go()[1], 0)
        vf = self.verification_file()
        rec = _load(vf)
        rec["spec_hash"] = self.legacy_hash(list(order))
        _save(vf, rec)
        return vf

    def test_reorder_is_stable_and_normalized(self):
        a = spec_hash(loop._plan_spec({"handler": "experiment_compare",
                                       "expected_fold_ids": ["f3", "f1", "f2"]}))
        b = spec_hash(loop._plan_spec({"handler": "experiment_compare",
                                       "expected_fold_ids": ["f1", "f2", "f3"]}))
        self.assertEqual(a, b)
        self.assertEqual(self.go()[1], 0)
        j, steps = self.steps()
        steps[0]["expected_fold_ids"] = ["f2", "f3", "f1"]
        _save(self.goals, j)
        for _ in range(2):
            result, code = self.go()
            self.assertEqual((code, result["executed"], result["needs_reconcile"]),
                             (0, 0, 0))

    def test_legacy_ticket_with_reordered_config_is_migrated(self):
        vf = self.make_legacy_ticket(["f3", "f2", "f1"])
        # 並び順だけ変えた設定。旧票のハッシュは現在の正規化ハッシュと違う。
        j, steps = self.steps()
        steps[0]["expected_fold_ids"] = ["f2", "f1", "f3"]
        _save(self.goals, j)
        plan = loop._plans(self.root, loop._load_goals(self.root))[0]
        self.assertNotEqual(_load(vf)["spec_hash"], plan["spec_hash"])
        before = vf.read_bytes()
        # 閲覧系（status / dry-run）は書き込まずに同値性を判定する
        st, scode = loop.status(self.root)
        self.assertEqual((scode, st["needs_reconcile"]), (0, 0))
        dry, dcode = loop.run_once(self.root, dry_run=True)
        self.assertEqual((dcode, dry["needs_reconcile"]), (0, 0))
        self.assertEqual(vf.read_bytes(), before)
        # run は再計算せず、票を新しい識別へ移行する（旧値は残す）
        result, code = self.go()
        self.assertEqual((code, result["executed"], result["needs_reconcile"]),
                         (0, 0, 0))
        self.assertTrue(result["outcomes"][0]["migrated_spec_hash"])
        rec = _load(vf)
        self.assertEqual(rec["spec_hash"], plan["spec_hash"])
        self.assertEqual(rec["migrated_from_spec_hash"],
                         self.legacy_hash(["f3", "f2", "f1"]))
        again, code = self.go()
        self.assertEqual((code, again["executed"], again["needs_reconcile"]),
                         (0, 0, 0))
        self.assertFalse(again["outcomes"][0]["migrated_spec_hash"])

    def test_unprovable_spec_hash_is_not_accepted(self):
        vf = self.make_legacy_ticket(["f3", "f2", "f1"])
        for forged in (
                spec_hash({"handler": "experiment_compare",
                           "expected_fold_ids": ["f1", "f2"],        # 削除
                           "aggregation": "mean_of_fold_scores"}),
                spec_hash({"handler": "experiment_compare",
                           "expected_fold_ids": ["f1", "f2", "f9"],  # 置換
                           "aggregation": "mean_of_fold_scores"}),
                spec_hash({"handler": "experiment_compare",
                           "expected_fold_ids": ["f1", "f2", "f3", "f4"],  # 追加
                           "aggregation": "mean_of_fold_scores"}),
                "0" * 64):
            rec = _load(vf)
            rec["spec_hash"] = forged
            _save(vf, rec)
            result, code = self.go()
            self.assertEqual(code, 3, forged)
            self.assertEqual(result["executed"], 0)
            self.assertEqual(result["needs_reconcile"], 1)
            self.assertEqual(_load(vf)["spec_hash"], forged)  # 書き換えない

    def test_equivalence_proof_requires_matching_artifact_set(self):
        plan = {"step": {"handler": "experiment_compare",
                         "expected_fold_ids": ["f1", "f2", "f3"]}}
        h = self.legacy_hash(["f3", "f1", "f2"])
        self.assertTrue(loop._legacy_spec_equivalent(plan, h, ["f1", "f2", "f3"]))
        # 保存された成果物のfold集合が違えば、ハッシュが再現できても認めない
        self.assertFalse(loop._legacy_spec_equivalent(plan, h, ["f1", "f2"]))
        self.assertFalse(loop._legacy_spec_equivalent(plan, h, None))
        self.assertFalse(loop._legacy_spec_equivalent(plan, "", ["f1", "f2", "f3"]))


# ---------------------------------------------------------------- C4
class C4QuestionValidationTest(Base):
    def cli(self, cmd, *flags):
        p = subprocess.run(
            [sys.executable, "-B", "-m", "agent_large", cmd, "--root",
             str(self.root), "--json", *flags],
            capture_output=True, text=True, timeout=60, cwd=REPO)
        return p.returncode, p.stdout, p.stderr

    def report_bytes(self):
        d = self.root / "private/reports"
        return {str(p.relative_to(d)): p.read_bytes()
                for p in sorted(d.rglob("*")) if p.is_file()}

    def set_question(self, value, *, drop=False):
        j, steps = self.steps()
        if drop:
            steps[1].pop("question", None)
        else:
            steps[1]["question"] = value
        _save(self.goals, j)

    def test_invalid_values_rejected_before_any_work(self):
        bad_values = [None, [], ["悪化したか"], {}, {"q": 1}, 0, 5, 1.5, True,
                      False, "", " ", "\n\t　"]
        for bad in bad_values:
            with self.subTest(question=bad):
                self.setUp()  # 毎回新しいルート
                self.set_question(bad)
                before_reports = self.report_bytes()
                rev_before = loop._ledger_snapshot(self.root)["revision"]
                for flags in (("--once",), ("--once", "--dry-run")):
                    code, out, err = self.cli("run", *flags)
                    self.assertEqual(code, 2, (flags, out, err))
                    self.assertEqual(err, "")
                    self.assertIn("question", json.loads(out)["error"])
                code, out, err = self.cli("status")
                self.assertEqual((code, err), (2, ""))
                self.assertEqual(self.report_bytes(), before_reports)
                snap = loop._ledger_snapshot(self.root)
                self.assertEqual(snap["revision"], rev_before)
                self.assertEqual(snap["tasks"], [])
                self.set_question(None, drop=True)
                self.assertEqual(loop.status(self.root)[0]["done"], 0)

    def test_later_invalid_step_does_not_leave_partial_run(self):
        """前段の比較が実行可能でも、後段の質問が不正なら何も実行しない。"""
        self.assertEqual(self.run_ok()[1], 0)
        d = _load(self.data)
        d["folds"][0]["candidate"] = 0.1     # 実行すれば新しい版になる入力変更
        _save(self.data, d)
        before_reports = self.report_bytes()
        before = loop._ledger_snapshot(self.root)
        self.set_question(None)
        code, out, err = self.cli("run", "--once")
        self.assertEqual((code, err), (2, ""))
        self.assertIn("error", json.loads(out))
        self.assertEqual(self.report_bytes(), before_reports)
        after = loop._ledger_snapshot(self.root)
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(len(after["tasks"]), len(before["tasks"]))
        self.assertEqual(len(after["effects"]), len(before["effects"]))

    def run_ok(self):
        return loop.run_once(self.root)

    def test_omitted_question_uses_default_text(self):
        self.set_question(None, drop=True)
        result, code = self.run_ok()
        self.assertEqual((code, result["waiting_for_user"]), (0, 1))
        self.assertIn(DEFAULT_QUESTION, self.morning.read_text(encoding="utf-8"))

    def test_valid_question_with_surrounding_space_is_kept(self):
        self.set_question("  追加で確認するか  ")
        result, code = self.run_ok()
        self.assertEqual((code, result["waiting_for_user"]), (0, 1))


# ---------------------------------------------------------------- C5
class C5RetiredRequestTest(Base):
    QUESTION = "悪化したfoldのデータ構成を調べるか"

    def review_step(self):
        return copy.deepcopy(EXAMPLE_REVIEW)

    def remove_review(self):
        j, steps = self.steps()
        self._review = steps.pop()
        _save(self.goals, j)

    def add_review(self, **changes):
        j, steps = self.steps()
        steps.append(dict(self._review, **changes))
        _save(self.goals, j)

    def test_removed_step_is_not_current_but_history_stays(self):
        first, _ = self.go()
        review_id = first["outcomes"][0]["review_task_id"]
        self.assertEqual(first["waiting_for_user"], 1)
        self.remove_review()
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"]), (0, 0))
        body = self.morning.read_text(encoding="utf-8")
        self.assertIn("要判断はありません。", body)
        self.assertNotIn("確認してほしいこと", body)
        self.assertNotIn(self.QUESTION, body)
        self.assertEqual(self.dashboard()["overview"]["approval_count"], 0)
        # 台帳には残り、status とダッシュボードから「廃止」として追える
        self.assertEqual(self.ledger().get_task(review_id)["state"],
                         "blocked-user-fact")
        st, _ = loop.status(self.root)
        self.assertEqual(st["review_requests"]["retired"], 1)
        self.assertEqual(st["review_requests"]["retired_unanswered"], 1)
        row = st["non_current_requests"][0]
        self.assertEqual((row["task_id"], row["status"], row["answered"]),
                         (review_id, "retired", False))
        self.assertEqual(self.dashboard()["non_current_requests"][0]["status"],
                         "retired")

    def test_readd_same_question_and_parents_restores_same_request(self):
        first, _ = self.go()
        review_id = first["outcomes"][0]["review_task_id"]
        self.remove_review()
        self.go()
        count = len(self.ledger().list_tasks())
        self.add_review()
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"]), (0, 1))
        self.assertEqual(len(self.ledger().list_tasks()), count)
        self.assertEqual(result["outcomes"][0]["review_task_id"], review_id)
        self.assertIn(self.QUESTION, self.morning.read_text(encoding="utf-8"))
        self.assertEqual(loop.status(self.root)[0]["review_requests"]["retired"], 0)

    def test_answered_request_is_not_asked_again_unless_question_changes(self):
        first, _ = self.go()
        review_id = first["outcomes"][0]["review_task_id"]
        self.answer(review_id, first["outcomes"][0]["input_version"])
        self.remove_review()
        result, _ = self.go()
        self.assertEqual(result["waiting_for_user"], 0)
        st, _ = loop.status(self.root)
        self.assertEqual(st["review_requests"]["retired"], 1)
        self.assertEqual(st["review_requests"]["retired_unanswered"], 0)
        self.assertTrue(st["non_current_requests"][0]["answered"])
        self.assertEqual(self.ledger().get_task(review_id)["state"], "done")
        count = len(self.ledger().list_tasks())
        self.add_review()
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"]), (0, 0))
        self.assertEqual(len(self.ledger().list_tasks()), count)
        self.assertEqual(loop.status(self.root)[0]["review_requests"]["retired"], 0)
        # 質問が変われば新規依頼
        j, steps = self.steps()
        steps[-1]["question"] = "別の観点で再確認するか"
        _save(self.goals, j)
        result, _ = self.go()
        self.assertEqual(result["waiting_for_user"], 1)
        self.assertEqual(len(self.ledger().list_tasks()), count + 1)
        self.assertEqual(self.ledger().get_task(review_id)["state"], "done")

    def test_readd_with_changed_question_creates_new_request(self):
        first, _ = self.go()
        old_id = first["outcomes"][0]["review_task_id"]
        self.remove_review()
        self.go()
        self.add_review(question="別の質問に変えました")
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"]), (0, 1))
        new_id = result["outcomes"][0]["review_task_id"]
        self.assertNotEqual(new_id, old_id)
        self.assertEqual(self.ledger().get_task(old_id)["state"], "held")
        body = self.morning.read_text(encoding="utf-8")
        self.assertIn("別の質問に変えました", body)
        self.assertNotIn(self.QUESTION, body)

    def test_readd_with_changed_parent_set_creates_new_request(self):
        """同じ入力・同じ質問でも、親集合が変われば別依頼（旧回答を流用しない）。"""
        j, steps = self.steps()
        review = steps.pop()
        self._review = review
        steps.append(self.compare_step("other", [], input_name="exp-001"))
        steps.append(review)
        _save(self.goals, j)
        first, _ = self.go()
        old_id = first["outcomes"][0]["review_task_id"]
        self.assertEqual(first["waiting_for_user"], 1)
        j, steps = self.steps()
        steps.pop()
        _save(self.goals, j)
        self.go()
        self.add_review(depends_on=["other"])
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"]), (0, 1))
        new = [t for t in self.review_tasks()
               if t["state"] == "blocked-user-fact"]
        self.assertEqual(len(new), 1)
        self.assertNotEqual(new[0]["task_id"], old_id)
        self.assertEqual(len(new[0]["depends_on"]), 1)
        self.assertIn(":other:", new[0]["depends_on"][0])
        self.assertEqual(self.ledger().get_task(old_id)["state"], "held")

    def test_manual_standalone_request_is_not_hidden(self):
        self.go()
        self.ledger().create_task(
            "manual:owner-question", "手動の確認", "research",
            state="blocked-user-fact",
            payload={"question": "手動で作った独立の質問"})
        self.remove_review()
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"]), (0, 1))
        body = self.morning.read_text(encoding="utf-8")
        self.assertIn("手動で作った独立の質問", body)
        st, _ = loop.status(self.root)
        self.assertEqual(st["review_requests"]["current"], 1)
        self.assertEqual(st["review_requests"]["retired"], 1)
        self.assertEqual(self.dashboard()["overview"]["approval_count"], 1)
        # 手動依頼は工程を足し戻しても重複・消失しない
        self.add_review()
        result, _ = self.go()
        self.assertEqual(result["waiting_for_user"], 2)

    def test_goal_removed_entirely_marks_requests_retired(self):
        self.go()
        j = _load(self.goals)
        j["goals"] = []
        _save(self.goals, j)
        result, code = self.go()
        self.assertEqual((code, result["waiting_for_user"]), (0, 0))
        st, _ = loop.status(self.root)
        self.assertEqual(st["review_requests"]["retired_unanswered"], 1)


class CurrentGraphTest(Base):
    def test_consumer_waits_for_replacement_even_when_old_review_was_answered(self):
        config, steps = self.steps()
        compare, review = steps
        steps.append(dict(compare, step_id="final", depends_on=[review["step_id"]]))
        _save(self.goals, config)
        first = self.go()[0]["outcomes"]
        self.assertEqual(first[1]["outcome"], "waiting_dependency")
        old_id = first[0]["review_task_id"]
        self.answer(old_id, first[0]["input_version"])
        review["question"] = "Check the changed hypothesis?"
        _save(self.goals, config)
        waiting = self.go()[0]["outcomes"]
        new_id = waiting[0]["review_task_id"]
        self.assertNotEqual(old_id, new_id)
        self.assertEqual(waiting[1]["outcome"], "waiting_dependency")
        self.assertIsNone(self.ledger().find_task(waiting[1]["task_id"]))
        self.answer(new_id, waiting[0]["input_version"])
        done = self.go()[0]["outcomes"]
        self.assertTrue(done[1]["executed"])
        self.assertEqual(self.ledger().get_task(done[1]["task_id"])["depends_on"], [new_id])
        self.assertEqual(self.go()[0]["executed"], 0)
        # Even the completed child ceases to be a current result on a third edit.
        review["question"] = "Check another hypothesis?"
        _save(self.goals, config)
        self.assertEqual(self.go()[0]["outcomes"][1]["outcome"], "waiting_dependency")
        self.assertEqual(len(self.dashboard()["overview"]["night_results"]), 1)

    def test_unsupported_review_graphs_rejected_without_partial_work(self):
        config, steps = self.steps()
        compare, review = steps
        for deps in ([], [review["step_id"]], [compare["step_id"], review["step_id"]]):
            with self.subTest(deps=deps):
                steps[:] = [compare, review, dict(review, step_id="last", depends_on=deps)]
                _save(self.goals, config)
                before = loop._ledger_snapshot(self.root)
                for op in (lambda: self.go(dry_run=True), self.go, lambda: loop.status(self.root)):
                    with self.assertRaises(loop.LocalLoopError) as error:
                        op()
                    self.assertEqual(error.exception.exit_code, 2)
                    self.assertIn("last", str(error.exception))
                after = loop._ledger_snapshot(self.root)
                for key in ("tasks", "effects", "revision", "run_pins"):
                    self.assertEqual(before[key], after[key])

    def test_retired_only_queue_is_idle_without_removing_history(self):
        first = self.go()[0]["outcomes"]
        review_id = first[0]["review_task_id"]
        config, steps = self.steps()
        steps.pop()
        _save(self.goals, config)
        self.assertEqual(self.go()[0]["waiting_for_user"], 0)
        dash = self.dashboard()
        self.assertNotIn(dash["overview"]["status"], ("blocked", "waiting_for_user"))
        self.assertEqual(dash["review_requests"]["retired_unanswered"], 1)
        self.assertEqual(self.ledger().get_task(review_id)["state"], "blocked-user-fact")

    def test_repaired_input_hides_only_the_historical_failure(self):
        config, steps = self.steps()
        steps.pop()
        _save(self.goals, config)
        self.break_first_input()
        result, code = self.go()
        self.assertEqual(code, 2)
        self.assertEqual(self.dashboard()["overview"]["status"], "blocked")
        failed_id = result["outcomes"][0]["task_id"]
        self.restore_first_input()
        self.assertEqual(self.go()[1], 0)
        self.assertNotEqual(self.dashboard()["overview"]["status"], "blocked")
        self.assertNotIn("失敗・入力不備:", self.morning.read_text())
        self.assertEqual(self.ledger().get_task(failed_id)["state"], "failed")
        # Similar metadata on an independent task must not hide its live failure.
        ledger = self.ledger()
        ledger.create_task("manual", "manual failure", "research", state="ready",
                           payload=ledger.get_task(failed_id)["payload"])
        ledger.transition("manual", "running")
        ledger.transition("manual", "failed")
        self.go()
        self.assertEqual(self.dashboard()["overview"]["status"], "blocked")
        self.assertIn("manual failure", self.morning.read_text())


EXAMPLE_REVIEW = {
    "step_id": "review", "handler": "user_review", "depends_on": ["compare"],
    "question": "悪化したfoldのデータ構成を調べるか、別の分割で再検証するか"}


if __name__ == "__main__":
    unittest.main()
