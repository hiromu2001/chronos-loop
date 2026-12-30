"""Chronos-Loop Claude版 Astra最大レビュー CL-01〜CL-04, CL-06〜CL-08 の回帰テスト。

受け入れ条件をそのまま検査する。架空のローカルデータだけを使い、ネットワーク・
外部実行はしない。条件を緩めた期待値・skip は置かない。
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_large import local_loop as loop
from agent_large.cli import main as cli_main
from agent_large.contracts.types import canonical, sha256_hex
from agent_large.ui import (ApprovalCard, NightResult, TaskItem,
                            build_dashboard, build_digest, render_html)
from agent_large.ui.live import dashboard_from_ledger
from agent_large.verify.evidence import EvidenceVerifier
from tests.test_chronos_c1_c5_regressions import Base, _load, _save


class ClBase(Base):
    """C1〜C5 の補助を引き継ぐ。成果物・台帳の場所を足す。"""

    def comparison_file(self, task_id: str | None = None) -> Path:
        files = sorted((self.root / "private/artifacts").rglob("comparison.json"))
        self.assertTrue(files)
        return files[0]

    def morning_text(self) -> str:
        return self.morning.read_text(encoding="utf-8")

    def html_text(self) -> str:
        return (self.root / "private/reports/dashboard.html").read_text(
            encoding="utf-8")

    def corrupt_valid_json(self, path: Path, candidate_mean: float = 0.999):
        """型検査を通るが、検証済みの内容とは違うJSONへ差し替える。"""
        data = _load(path)
        data["candidate_mean"] = candidate_mean
        path.write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------- CL-01
class Cl01VerifiedContentTest(ClBase):
    def test_artifact_changed_after_verification_never_reaches_reports(self):
        self.assertEqual(self.go()[1], 0)
        before = self.morning_text()
        self.assertIn("0.550", before)
        path = self.comparison_file()
        real = loop._inspect_runtime_state
        state = {"done": False}

        def inspect_then_mutate(*args, **kwargs):
            out = real(*args, **kwargs)
            # 報告生成が行った検証の直後（表示用の組み立ての前）に成果物が更新される
            caller = sys._getframe(1).f_code.co_name
            if not state["done"] and caller == "_generate_reports":
                state["done"] = True
                self.corrupt_valid_json(path)
            return out

        with patch.object(loop, "_inspect_runtime_state", inspect_then_mutate):
            result, code = self.go()
        self.assertTrue(state["done"])
        for text in (self.morning_text(),
                     (self.root / "private/reports/digest-evening.md").read_text("utf-8"),
                     json.dumps(self.dashboard(), ensure_ascii=False),
                     self.html_text()):
            self.assertNotIn("0.999", text)
        # 完了成果として出さず、照合待ちにする
        self.assertEqual(self.dashboard()["overview"]["night_results"], [])
        self.assertEqual(self.dashboard()["needs_reconcile"], 1)
        self.assertIn("照合待ち", self.morning_text())
        self.assertEqual(code, 3)

    def test_artifact_updated_between_verify_and_display_check_is_detected(self):
        """検証→表示用の組み立て→置換直前の再確認 のどこで変わっても公開されない。"""
        self.assertEqual(self.go()[1], 0)
        path = self.comparison_file()
        real = loop._build_report_files
        state = {"n": 0}

        def build_then_mutate(*args, **kwargs):
            out = real(*args, **kwargs)
            if state["n"] == 0:
                state["n"] += 1
                self.corrupt_valid_json(path, 0.777)
            return out

        with patch.object(loop, "_build_report_files", build_then_mutate):
            self.go()
        for text in (self.morning_text(), json.dumps(self.dashboard()),
                     self.html_text()):
            self.assertNotIn("0.777", text)
        self.assertEqual(self.dashboard()["needs_reconcile"], 1)

    def test_artifact_deleted_right_after_verification_is_reconcile_not_done(self):
        self.assertEqual(self.go()[1], 0)
        path = self.comparison_file()
        real = loop._inspect_runtime_state
        state = {"done": False}

        def inspect_then_delete(*args, **kwargs):
            out = real(*args, **kwargs)
            if not state["done"] and \
                    sys._getframe(1).f_code.co_name == "_generate_reports":
                state["done"] = True
                path.unlink()
            return out

        with patch.object(loop, "_inspect_runtime_state", inspect_then_delete):
            self.go()
        self.assertEqual(self.dashboard()["overview"]["night_results"], [])
        self.assertEqual(self.dashboard()["needs_reconcile"], 1)
        self.assertNotIn("0.550", self.morning_text())

    def test_unreadable_artifact_is_reconcile_and_consistent_with_children(self):
        """読取失敗が子工程・確認依頼の有効性判定と食い違わない (unreadable 専用経路なし)。"""
        j, steps = self.steps()
        self.add_input("second", "second-exp", tweak=0.01)
        steps.insert(1, self.compare_step("second", ["compare"]))
        steps[-1]["depends_on"] = ["second"]
        _save(self.goals, j)
        self.assertEqual(self.go()[1], 0)
        self.assertEqual(len(self.dashboard()["overview"]["night_results"]), 2)
        path = sorted((self.root / "private/artifacts").rglob("comparison.json"))[0]
        owner = _load(path)["experiment_id"]
        # 親（compare）の成果物を、ファイルではなくディレクトリへ差し替えて読取失敗にする
        parent = next(p for p in sorted((self.root / "private/artifacts").rglob(
            "comparison.json")) if _load(p)["experiment_id"] == "exp-001"
            ) if owner != "exp-001" else path
        parent.unlink()
        parent.mkdir()
        self.go()
        dash = self.dashboard()
        self.assertEqual(dash["overview"]["night_results"], [])
        self.assertEqual(dash["overview"]["approval_count"], 0)  # 確認依頼も止まる
        self.assertGreaterEqual(dash["needs_reconcile"], 1)
        st, code = loop.status(self.root)
        self.assertEqual(code, 3)
        # 画面・報告・status で照合待ちのタスクIDが一致する
        self.assertEqual(dash["needs_reconcile_tasks"], st["needs_reconcile_tasks"])
        self.assertEqual(st["review_requests"]["current"], 0)
        self.assertEqual(st["review_requests"]["suspended"], 1)

    def test_summary_line_comes_from_the_verified_bytes(self):
        """検証したバイト列から要約を作る。検証後の差し替えは、要約に混ざらず、
        次の再確認で検出される。"""
        self.assertEqual(self.go()[1], 0)
        snap = loop._ledger_snapshot(self.root)
        plan = loop._plans(self.root, loop._load_goals(self.root),
                           tasks=snap["tasks"])[0]
        path = self.comparison_file()
        original = path.read_bytes()
        real_verify = EvidenceVerifier.verify

        def verify_then_mutate(inst, specs):
            result = real_verify(inst, specs)
            self.corrupt_valid_json(path)
            return result

        with patch.object(EvidenceVerifier, "verify", verify_then_mutate):
            state, summary = loop._artifact_state(self.root, plan)
        self.assertEqual(state, "valid")
        self.assertIn("0.550", summary["line"])
        self.assertNotIn("0.999", summary["line"])
        self.assertEqual(summary["sha256"], hashlib.sha256(original).hexdigest())
        # 差し替え後の再確認は同じ判定で不一致になる（表示直前の再確認が使う）
        again, reason = loop._verify_done_task(self.root, plan, snap)
        self.assertIsNone(again)
        self.assertTrue(reason)
        path.write_bytes(original)
        again, reason = loop._verify_done_task(self.root, plan, snap)
        self.assertEqual((again, reason), (summary, None))

    def test_content_changed_while_the_verifier_runs_is_invalid(self):
        self.assertEqual(self.go()[1], 0)
        snap = loop._ledger_snapshot(self.root)
        plan = loop._plans(self.root, loop._load_goals(self.root),
                           tasks=snap["tasks"])[0]
        path = self.comparison_file()
        real_verify = EvidenceVerifier.verify

        def mutate_then_verify(inst, specs):
            self.corrupt_valid_json(path)  # 読取りの後・検証器の読取りの前に変わる
            return real_verify(inst, specs)

        with patch.object(EvidenceVerifier, "verify", mutate_then_verify):
            state, summary = loop._artifact_state(self.root, plan)
        self.assertNotEqual(state, "valid")
        self.assertIsNone(summary)


# ---------------------------------------------------------------- CL-02
class Cl02AnswerEvidenceTest(ClBase):
    def chain_with_review_consumer(self):
        config, steps = self.steps()
        compare, review = steps
        steps.append(dict(compare, step_id="final", depends_on=[review["step_id"]]))
        _save(self.goals, config)
        first = self.go()[0]["outcomes"]
        review_id = first[0]["review_task_id"]
        self.answer(review_id, first[0]["input_version"])
        done = self.go()[0]["outcomes"]
        self.assertTrue(done[1]["executed"])
        return review_id, done[1]["task_id"]

    def evidence_file(self) -> Path:
        return self.root / "private/artifacts/answer.txt"

    def test_deleted_answer_evidence_blocks_children_and_requeues_nothing(self):
        review_id, final_id = self.chain_with_review_consumer()
        self.assertEqual(loop.status(self.root)[1], 0)
        task_count = len(self.ledger().list_tasks())
        self.evidence_file().unlink()
        st, code = loop.status(self.root)
        self.assertEqual(code, 3)
        self.assertIn(review_id, st["needs_reconcile_tasks"])
        detail = {d["task_id"]: d["reasons"] for d in st["needs_reconcile_details"]}
        self.assertIn("回答の証拠", detail[review_id][0])
        # dry-run / run も子工程を解放しない
        plan = {p["task_id"]: p for p in self.go(dry_run=True)[0]["planned"]}
        self.assertEqual(plan[final_id]["action"], "waiting_dependency")
        outcomes = self.go()[0]["outcomes"]
        self.assertEqual(outcomes[1]["outcome"], "waiting_dependency")
        self.assertFalse(outcomes[1]["executed"])
        # 現行成果への掲載も止まる
        dash = self.dashboard()
        self.assertEqual(len(dash["overview"]["night_results"]), 1)  # compare だけ
        self.assertEqual([p["task_id"] for p in dash["previous_results"]],
                         [final_id])
        self.assertIn(review_id, dash["needs_reconcile_tasks"])
        # 台帳には何も足されない（再質問を作らない）
        self.assertEqual(len(self.ledger().list_tasks()), task_count)

    def test_changed_answer_evidence_blocks_and_restored_evidence_releases(self):
        review_id, final_id = self.chain_with_review_consumer()
        path = self.evidence_file()
        original = path.read_bytes()
        count = len(self.ledger().list_tasks())
        path.write_text("tampered", encoding="utf-8")  # 同じサイズ・別内容
        st, code = loop.status(self.root)
        self.assertEqual(code, 3)
        self.assertIn(review_id, st["needs_reconcile_tasks"])
        self.assertEqual(self.go()[0]["outcomes"][1]["outcome"],
                         "waiting_dependency")
        # 有効な証拠が戻れば、不要な再質問を発行せずそのまま解放される
        path.write_bytes(original)
        st, code = loop.status(self.root)
        self.assertEqual((code, st["needs_reconcile"]), (0, 0))
        result, code = self.go()
        self.assertEqual(code, 0)
        self.assertEqual(result["outcomes"][1]["outcome"], "already_done")
        self.assertEqual(len(self.ledger().list_tasks()), count)
        self.assertEqual(self.dashboard()["overview"]["approval_count"], 0)
        self.assertEqual(len(self.dashboard()["overview"]["night_results"]), 2)

    def test_answer_evidence_is_checked_against_pin_and_records(self):
        review_id, _ = self.chain_with_review_consumer()
        snap = loop._ledger_snapshot(self.root)
        task = snap["tasks"] and next(
            t for t in snap["tasks"] if t["task_id"] == review_id)
        self.assertIsNone(loop._answer_evidence_problem(self.root, task, snap))
        # 対象実行（run_id）が固定と一致しない記録だけでは通さない
        broken = {**snap, "evidence_by_task": {review_id: [
            dict(r, run_id="other-run") for r in snap["evidence_by_task"][review_id]]}}
        self.assertIn("固定された実行",
                      loop._answer_evidence_problem(self.root, task, broken))
        # 試行番号
        broken = {**snap, "evidence_by_task": {review_id: [
            dict(r, attempt_no=9) for r in snap["evidence_by_task"][review_id]]}}
        self.assertIn("固定された実行",
                      loop._answer_evidence_problem(self.root, task, broken))
        # 証拠ハッシュ
        broken = {**snap, "evidence_by_task": {review_id: [
            dict(r, sha256="0" * 64) for r in snap["evidence_by_task"][review_id]]}}
        self.assertIn("ハッシュ",
                      loop._answer_evidence_problem(self.root, task, broken))
        # 証拠仕様（必須成果物のパス）
        pins = dict(snap["run_pins"])
        pins[review_id] = dict(pins[review_id], required=[
            {"path": "private/artifacts/not-answer.txt", "kind": "text",
             "min_size": 1}])
        broken = {**snap, "run_pins": pins}
        self.assertIn("必須成果物",
                      loop._answer_evidence_problem(self.root, task, broken))
        # 記録そのものが無い
        broken = {**snap, "evidence_by_task": {}}
        self.assertIn("記録がありません",
                      loop._answer_evidence_problem(self.root, task, broken))

    def test_changed_question_marks_old_answer_non_current_not_reconcile(self):
        """質問・親集合が変わった回答は現在の依頼ではなく、証拠を失っても照合待ちにしない。"""
        review_id, _ = self.chain_with_review_consumer()
        config, steps = self.steps()
        steps[1]["question"] = "別の観点で確認するか"
        _save(self.goals, config)
        self.evidence_file().unlink()
        st, _ = loop.status(self.root)
        self.assertNotIn(review_id, st["needs_reconcile_tasks"])


# ---------------------------------------------------------------- CL-03
class Cl03ReconcileVisibleEverywhereTest(ClBase):
    def lose_artifact(self):
        self.assertEqual(self.go()[1], 0)
        self.comparison_file().unlink()
        self.go()

    def test_html_json_digest_and_status_agree_on_reconcile(self):
        self.lose_artifact()
        st, code = loop.status(self.root)
        dash = self.dashboard()
        self.assertEqual(code, 3)
        self.assertEqual(st["needs_reconcile"], 1)
        ov = dash["overview"]
        self.assertEqual((dash["needs_reconcile"], ov["needs_reconcile"]), (1, 1))
        self.assertEqual(ov["status"], "needs_reconcile")
        self.assertEqual(len(ov["needs_reconcile_items"]), 1)
        self.assertEqual(ov["needs_reconcile_items"][0]["task_id"],
                         st["needs_reconcile_tasks"][0])
        html = self.html_text()
        self.assertIn("照合待ち1件", html)
        self.assertIn("完了や待機中ではありません", html)
        self.assertNotIn("待機中（実行中", html)
        self.assertIn("照合待ち: 1件", self.morning_text())
        self.assertIn(st["needs_reconcile_details"][0]["reasons"][0],
                      self.morning_text())
        self.assertIn(st["needs_reconcile_details"][0]["reasons"][0], html)
        text = build_digest(dash, "morning")
        self.assertIn("照合待ち", text)

    def test_history_completion_is_separated_from_current_completion(self):
        self.lose_artifact()
        st, _ = loop.status(self.root)
        self.assertEqual((st["done_history"], st["done_current"], st["done"]),
                         (1, 0, 0))
        self.assertIsNone(st["last_success_at"])  # 履歴上の完了は成功実績にしない
        ov = self.dashboard()["overview"]
        self.assertEqual((ov["completed_history"], ov["completed_current"]), (1, 0))
        self.assertEqual(ov["counts"]["done"], 0)
        self.assertIn("現在有効な完了0（履歴上の完了1）", self.html_text())
        research = next(t for t in self.dashboard()["tabs"]
                        if t["domain"] == "research")
        self.assertEqual(research["done_unverified"], 1)
        self.assertEqual(research["counts"]["done"], 0)

    def test_healthy_state_still_reports_current_completion_and_success(self):
        self.assertEqual(self.go()[1], 0)
        st, _ = loop.status(self.root)
        self.assertEqual((st["done"], st["done_history"]), (1, 1))
        self.assertIsNotNone(st["last_success_at"])
        self.assertEqual(self.dashboard()["overview"]["status"], "waiting_for_user")
        self.assertNotIn("照合待ち", self.html_text())

    def test_night_results_exclude_reconcile_but_exclusion_is_not_hidden(self):
        self.lose_artifact()
        self.assertEqual(self.dashboard()["overview"]["night_result_count"], 0)
        self.assertIn("検証済みの成果はまだありません", self.morning_text())
        self.assertIn("照合待ち", self.morning_text())


# ---------------------------------------------------------------- CL-04
def _verified_night(**kw) -> NightResult:
    base = dict(domain="research", title="夜間成果", summary="要約",
                evidence_count=1,
                verified_at="2026-12-30T03:00:00+09:00", outcome_id="out-1",
                reference="private/artifacts/out-1.json", input_version="v1",
                window_start="2026-12-29T22:00:00+09:00",
                window_end="2026-12-30T06:00:00+09:00")
    base.update(kw)
    return NightResult(**base)


class Cl04UnverifiedResultsTest(ClBase):
    def test_unverified_night_result_is_not_counted_in_any_surface(self):
        bare = NightResult("research", "未検証の成果", "それらしい要約", 0)
        dash = build_dashboard(night_results=[bare])
        ov = dash["overview"]
        self.assertEqual(ov["night_result_count"], 0)
        self.assertTrue(ov["night_results_measured"])
        self.assertEqual(ov["night_results"], [])
        self.assertEqual(ov["unverified_night_result_count"], 1)
        self.assertEqual(set(ov["unverified_night_results"][0]["missing"]),
                         {"evidence_count", "verified_at", "outcome_id",
                          "reference", "input_version", "window"})
        self.assertIn("夜間の成果: 0件", build_digest(dash, "morning"))
        self.assertIn("参考情報", build_digest(dash, "morning"))
        self.assertIn("夜間成果（0件）", render_html(dash))
        self.assertIn("参考情報", render_html(dash))

    def test_each_required_field_is_individually_required(self):
        for field, empty in (("evidence_count", 0), ("verified_at", ""),
                             ("outcome_id", ""), ("reference", ""),
                             ("input_version", ""), ("window_start", ""),
                             ("window_end", ""),
                             ("verified_at", "2026-12-30T03:00:00")):  # 時差なし
            with self.subTest(field=field, value=empty):
                dash = build_dashboard(night_results=[_verified_night(**{field: empty})])
                self.assertEqual(dash["overview"]["night_result_count"], 0)
        ok = build_dashboard(night_results=[_verified_night()])
        self.assertEqual(ok["overview"]["night_result_count"], 1)

    def test_dashboard_from_ledger_does_not_list_unverified_night_result(self):
        self.assertEqual(self.go()[1], 0)
        db = self.root / "private/ledger.sqlite"
        bare = NightResult("research", "未検証", "x", 0)
        dash = dashboard_from_ledger(db, night_results=[bare])
        self.assertEqual(dash["overview"]["night_result_count"], 0)
        self.assertEqual(dash["overview"]["unverified_night_result_count"], 1)
        self.assertNotIn("未検証", " ".join(
            n["title"] for n in dash["overview"]["night_results"]))
        self.assertNotIn("夜間の成果: 1件", build_digest(dash, "morning"))

    def test_results_outside_the_window_are_not_counted_as_new_night_results(self):
        old = _verified_night(verified_at="2026-12-20T03:00:00+09:00")
        fresh = _verified_night(title="今夜", outcome_id="out-2")
        window = (_epoch("2026-12-29T22:00:00+09:00"),
                  _epoch("2026-12-30T06:00:00+09:00"))
        dash = build_dashboard(night_results=[old, fresh], night_window=window)
        ov = dash["overview"]
        self.assertEqual(ov["night_result_count"], 1)
        self.assertEqual(ov["night_results"][0]["title"], "今夜")
        self.assertEqual(len(ov["earlier_results"]), 1)
        text = build_digest(dash, "morning")
        self.assertIn("夜間の成果: 1件", text)
        self.assertIn("過去の有効成果", text)
        self.assertIn(
            "対象時間帯 2026-12-29T22:00:00+09:00〜2026-12-30T06:00:00+09:00", text)

    def test_local_loop_does_not_recount_old_valid_results_as_tonights(self):
        self.assertEqual(self.go()[1], 0)
        self.assertEqual(self.dashboard()["overview"]["night_result_count"], 1)
        cfg = loop._load_config(self.root)
        disabled = loop._load_disabled(self.root)
        loop._generate_reports(self.root, cfg, disabled,
                               now=time.time() + 3 * 86400)
        ov = self.dashboard()["overview"]
        self.assertEqual(ov["night_result_count"], 0)
        self.assertEqual(len(ov["earlier_results"]), 1)
        self.assertIn("過去の有効成果", self.morning_text())
        self.assertIn("今回の対象時間帯に新しく検証された成果はありません",
                      self.morning_text())
        # 当夜の成果は、検証記録・対象版・対象時間帯を持つ
        loop._generate_reports(self.root, cfg, disabled, now=time.time())
        night = self.dashboard()["overview"]["night_results"][0]
        for key in ("verified_at", "outcome_id", "reference", "input_version",
                    "window_start", "window_end"):
            self.assertTrue(night[key], key)

    def test_ledger_dashboard_classifies_requests_like_the_local_loop(self):
        first, _ = self.go()
        review_id = first["outcomes"][0]["review_task_id"]
        db = self.root / "private/ledger.sqlite"
        goals = loop._load_goals(self.root)
        # 現行の目標設定なら要判断に数える（質問つき）
        dash = dashboard_from_ledger(db, goals=goals, root=self.root)
        self.assertEqual(dash["overview"]["approval_count"], 1)
        self.assertEqual(dash["overview"]["approvals"][0]["task_id"], review_id)
        # 目標設定から確認工程が外れたら、台帳上は待ちでも要判断に数えない
        config, steps = self.steps()
        steps.pop()
        _save(self.goals, config)
        goals = loop._load_goals(self.root)
        dash = dashboard_from_ledger(db, goals=goals, root=self.root)
        self.assertEqual(dash["overview"]["approval_count"], 0)
        self.assertEqual(dash["review_requests"]["retired"], 1)
        self.assertEqual(dash["non_current_requests"][0]["task_id"], review_id)
        # 現行の目標設定と照合できない呼出しでは、確認依頼を要判断に数えない
        dash = dashboard_from_ledger(db)
        self.assertEqual(dash["overview"]["approval_count"], 0)
        self.assertEqual(dash["unclassified_requests"][0]["task_id"], review_id)
        self.assertEqual(loop.status(self.root)[0]["review_requests"]["retired"], 1)

    def test_ledger_dashboard_shows_reconcile_from_the_shared_judgement(self):
        self.assertEqual(self.go()[1], 0)
        self.comparison_file().unlink()
        db = self.root / "private/ledger.sqlite"
        dash = dashboard_from_ledger(db, goals=loop._load_goals(self.root),
                                     root=self.root)
        self.assertEqual(dash["overview"]["needs_reconcile"], 1)
        self.assertEqual(dash["overview"]["status"], "needs_reconcile")
        self.assertEqual(dash["overview"]["counts"]["done"], 0)


def _epoch(text: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(text).timestamp()


# ---------------------------------------------------------------- CL-06
class Cl06TaskIdentityCollisionTest(ClBase):
    def to_compare_with_same_id(self):
        """確認工程 review を、同じ step_id・同じ入力版の比較工程へ変える。"""
        config, steps = self.steps()
        steps[-1] = dict(self.compare_step("review", [], input_name="exp-001"),
                         depends_on=["compare"])
        _save(self.goals, config)

    def snapshot_state(self):
        snap = loop._ledger_snapshot(self.root)
        return {k: snap[k] for k in ("tasks", "effects", "revision", "run_pins")}

    def test_changed_step_kind_is_rejected_before_any_work(self):
        self.assertEqual(self.go()[1], 0)
        review_id = self.go()[0]["outcomes"][0]["review_task_id"]
        self.to_compare_with_same_id()
        before = self.snapshot_state()
        for op in (lambda: self.go(dry_run=True), self.go,
                   lambda: loop.status(self.root)):
            with self.assertRaises(loop.LocalLoopError) as caught:
                op()
            error = caught.exception
            self.assertEqual((error.exit_code, error.code),
                             (2, "task_identity_collision"))
            self.assertIn("review", str(error))
        self.assertEqual(self.snapshot_state(), before)  # 台帳への変更0
        self.assertEqual(self.ledger().get_task(review_id)["state"],
                         "blocked-user-fact")

    def test_cli_returns_the_structured_error(self):
        self.assertEqual(self.go()[1], 0)
        self.to_compare_with_same_id()
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_main(["run", "--once", "--root", str(self.root), "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["code"], "task_identity_collision")

    def test_new_step_id_resolves_the_collision(self):
        self.assertEqual(self.go()[1], 0)
        self.to_compare_with_same_id()
        config, steps = self.steps()
        steps[-1]["step_id"] = "review2"
        _save(self.goals, config)
        result, code = self.go()
        self.assertEqual(code, 0)
        self.assertEqual(result["outcomes"][1]["outcome"], "done")

    def test_review_id_that_would_clash_with_a_comparison_gets_a_distinct_id(self):
        config, steps = self.steps()
        self.add_input("base", "base-exp")
        steps[:] = [self.compare_step("base"),
                    self.compare_step("x", [], input_name="base")]
        _save(self.goals, config)
        self.assertEqual(self.go()[1], 0)
        compare_x = [t for t in self.ledger().list_tasks()
                     if t["payload"].get("step_id") == "x"][0]["task_id"]
        config, steps = self.steps()
        steps[1] = {"step_id": "x", "handler": "user_review",
                    "depends_on": ["base"]}
        _save(self.goals, config)
        result, code = self.go()
        self.assertEqual(code, 0)
        review = result["outcomes"][0]["review_task_id"]
        self.assertNotEqual(review, compare_x)  # 比較タスクを確認依頼として流用しない
        self.assertEqual(self.ledger().get_task(compare_x)["state"], "done")
        self.assertEqual(self.ledger().get_task(review)["payload"]["handler"],
                         "user_review")


# ---------------------------------------------------------------- CL-07
class Cl07NumericOverflowTest(ClBase):
    def set_folds(self, folds):
        d = _load(self.data)
        d["folds"] = folds
        # 311桁の整数など、JSON標準ライブラリの既定で書ける形で保存する
        self.data.write_text(json.dumps(d), encoding="utf-8")

    def assert_invalid_without_side_effects(self, expected_fragment: str = ""):
        before = loop._ledger_snapshot(self.root)["effects"]
        result, code = self.go()
        self.assertEqual(code, 2)
        self.assertEqual(result["outcomes"][0]["outcome"], "invalid_input")
        self.assertIn("invalid_input", result["exit_reasons"])
        self.assertEqual(result["executed"], 0)
        self.assertEqual(loop._ledger_snapshot(self.root)["effects"], before)
        self.assertEqual(list((self.root / "private/artifacts").rglob("*.json")), [])
        if expected_fragment:
            self.assertIn(expected_fragment, result["outcomes"][0]["reason"])
        return result

    def test_311_digit_integer_is_invalid_input_not_a_crash(self):
        big = 10 ** 310
        self.set_folds([{"id": "f1", "baseline": big, "candidate": 1.0},
                        {"id": "f2", "baseline": 0.6, "candidate": 0.61},
                        {"id": "f3", "baseline": 0.55, "candidate": 0.53}])
        self.assert_invalid_without_side_effects("有限の数値")
        # dry-run も同じ判定で、例外にしない
        planned = self.go(dry_run=True)[0]["planned"]
        self.assertEqual(planned[0]["action"], "invalid_input")

    def test_finite_huge_values_whose_mean_overflows_are_rejected_before_effects(self):
        self.set_folds([{"id": f"f{i}", "baseline": 1.7e308, "candidate": 1.0}
                        for i in (1, 2, 3)])
        d = _load(self.goals)
        d["goals"][0]["steps"][0]["expected_fold_ids"] = ["f1", "f2", "f3"]
        _save(self.goals, d)
        self.assert_invalid_without_side_effects("有限")

    def test_difference_overflow_is_rejected(self):
        self.set_folds([{"id": "f1", "baseline": -1.7e308, "candidate": 1.7e308},
                        {"id": "f2", "baseline": 0.6, "candidate": 0.61},
                        {"id": "f3", "baseline": 0.55, "candidate": 0.53}])
        self.assert_invalid_without_side_effects("有限")

    def test_status_and_validation_never_raise_overflow(self):
        self.set_folds([{"id": "f1", "baseline": 10 ** 310, "candidate": 1.0},
                        {"id": "f2", "baseline": 0.6, "candidate": 0.61},
                        {"id": "f3", "baseline": 0.55, "candidate": 0.53}])
        loop.status(self.root)  # OverflowError にならない
        with self.assertRaises(loop.InputInvalid):
            loop._validate_experiment(_load(self.data))
        self.assertFalse(loop._is_finite_number(10 ** 310))
        self.assertTrue(loop._is_finite_number(10 ** 300))
        with self.assertRaises(ValueError):
            loop._fmt(10 ** 310)

    def test_normal_input_is_unchanged(self):
        result, code = self.go()
        self.assertEqual(code, 0)
        self.assertEqual(result["outcomes"][0]["outcome"], "done")


# ---------------------------------------------------------------- CL-08
class Cl08ApprovalCardMatchesRequestTest(ClBase):
    QUESTION = "悪化したfoldを調べるか、別の分割で再検証するか"

    def test_card_shows_the_current_question_target_and_decision_kind(self):
        config, steps = self.steps()
        steps[-1]["question"] = self.QUESTION
        _save(self.goals, config)
        first, _ = self.go()
        review_id = first["outcomes"][0]["review_task_id"]
        parent_id = first["outcomes"][0]["task_id"]
        card = self.dashboard()["overview"]["approvals"][0]
        self.assertEqual(card["question"], self.QUESTION)
        self.assertEqual(card["target_ids"], [parent_id])
        self.assertEqual((card["kind"], card["decision_kind"]),
                         ("user_fact", "user_fact"))
        self.assertEqual(card["task_id"], review_id)
        html = self.html_text()
        self.assertIn(self.QUESTION, html)
        self.assertIn("要回答", html)  # 既定の「要判断」ではなく判断種別で出る
        self.assertIn(parent_id, html)
        tab = next(t for t in self.dashboard()["tabs"] if t["domain"] == "research")
        self.assertEqual(tab["approvals"][0]["question"], self.QUESTION)
        self.assertIn(self.QUESTION, build_digest(self.dashboard(), "morning"))

    def test_changed_question_changes_the_card_and_its_bound_hash(self):
        first, _ = self.go()
        old_card = self.dashboard()["overview"]["approvals"][0]
        config, steps = self.steps()
        steps[-1]["question"] = self.QUESTION
        _save(self.goals, config)
        self.go()
        cards = self.dashboard()["overview"]["approvals"]
        self.assertEqual(len(cards), 1)  # 旧質問は現在の依頼として並ばない
        self.assertEqual(cards[0]["question"], self.QUESTION)
        self.assertNotEqual(cards[0]["payload_sha"], old_card["payload_sha"])
        self.assertNotEqual(cards[0]["task_id"], old_card["task_id"])

    def test_display_fields_come_from_the_bound_payload(self):
        payload = {"task_id": "t", "question": "Q?", "target_ids": ["a", "b"]}
        card = ApprovalCard("x", "research", "確認", payload, kind="user_fact",
                            task_id="t")
        shown = card.to_dict()
        self.assertEqual((shown["question"], shown["target_ids"]),
                         ("Q?", ["a", "b"]))
        self.assertEqual(shown["payload_sha"], sha256_hex(canonical(payload)))
        other = ApprovalCard("x", "research", "確認",
                             dict(payload, question="別の質問?"),
                             kind="user_fact", task_id="t")
        self.assertNotEqual(card.payload_sha, other.payload_sha)
        self.assertEqual(other.to_dict()["question"], "別の質問?")

    def test_ledger_dashboard_card_carries_question_and_targets(self):
        config, steps = self.steps()
        steps[-1]["question"] = self.QUESTION
        _save(self.goals, config)
        first, _ = self.go()
        db = self.root / "private/ledger.sqlite"
        dash = dashboard_from_ledger(db, goals=loop._load_goals(self.root),
                                     root=self.root)
        card = dash["overview"]["approvals"][0]
        self.assertEqual(card["question"], self.QUESTION)
        self.assertEqual(card["target_ids"], [first["outcomes"][0]["task_id"]])
        self.assertEqual(card["decision_kind"], "user_fact")


if __name__ == "__main__":
    unittest.main()
