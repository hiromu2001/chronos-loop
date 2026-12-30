"""Chronos-Loop 本人レビュー R01〜R12 の回帰テスト。

一時ディレクトリと架空データのみを使う。外部接続・導入処理・設定変更は行わない。
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agent_large import local_loop as loop
from agent_large.airoute.workflow import StageWorkflow
from agent_large.kernel import Ledger
from agent_large.metrics import collector, kpi
from agent_large.ui.atomic import PublishError, publish_set
from scripts import model_setup

ROOT = Path(__file__).resolve().parents[1]


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


class _TempCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)


class LocalLoopRegressions(_TempCase):
    def setUp(self):
        super().setUp()
        _, code = loop.init_root(self.root, example="research")
        self.assertEqual(code, 0)
        self.data = self.root / "private/inbox/exp-001.json"
        self.goals = self.root / "private/goals.json"
        self.morning = self.root / "private/reports/digest-morning.md"
        self.evening = self.root / "private/reports/digest-evening.md"
        self.dashboard = self.root / "private/reports/dashboard.json"

    def first_result(self):
        result, code = loop.run_once(self.root)
        self.assertEqual((code, result["executed"]), (0, 1))
        return result["outcomes"][0]

    def pair(self, *, use_same_data: bool):
        goals = _load(self.goals)
        goal = goals["goals"][0]
        parent = goal["steps"][0]
        second = self.data.with_name("b.json")
        data = _load(self.data)
        if not use_same_data:
            data["experiment_id"] = "exp-002"
        _save(second, data)
        child = dict(
            parent, step_id="second", input_ref="private/inbox/b.json",
            depends_on=[parent["step_id"]])
        goal["steps"] = [parent, child]
        _save(self.goals, goals)

    def tamper_result(self):
        first = self.first_result()
        summary = first["summary"]
        path = self.root / summary["artifact_ref"]
        original_bytes = path.read_bytes()
        data = _load(path)
        data.update(candidate_mean=0.123, delta=-0.427)
        _save(path, data)
        result, code = loop.run_once(self.root)
        self.assertEqual(
            (code, result["executed"], result["outcomes"][0]["outcome"]),
            (3, 0, "needs_reconcile"))
        return first, path, original_bytes, result

    def test_control_unchanged_input_runs_only_once(self):
        self.first_result()
        again, code = loop.run_once(self.root)
        self.assertEqual(
            (code, again["executed"], again["waiting_for_user"]), (0, 0, 1))

    # --- R01 ---
    def test_r01_all_four_observers_match_and_exclude_unverified(self):
        first, _, _, run_res = self.tamper_result()
        status_res, status_code = loop.status(self.root)
        plan_res, plan_code = loop.run_once(self.root, dry_run=True)
        morning = self.morning.read_text(encoding="utf-8")
        evening = self.evening.read_text(encoding="utf-8")
        dashboard = _load(self.dashboard)

        self.assertEqual(
            (run_res["needs_reconcile"], status_res["needs_reconcile"],
             status_code, plan_code, plan_res["planned"][0]["action"]),
            (1, 1, 3, 3, "needs_reconcile"))
        self.assertIn(first["task_id"], status_res["needs_reconcile_tasks"])
        for body in (morning, evening):
            self.assertNotIn("0.123", body)
            self.assertIn("照合", body)
            self.assertIn(first["task_id"], body)
        self.assertEqual(dashboard["overview"]["night_results"], [])

    def test_r01_restored_artifact_clears_reconcile(self):
        _, path, original_bytes, _ = self.tamper_result()
        # dry-run は変更しない
        plan_res, plan_code = loop.run_once(self.root, dry_run=True)
        self.assertEqual((plan_code, plan_res["planned"][0]["action"]),
                         (3, "needs_reconcile"))
        # 元の正しい値に戻すと照合待ちが解けて完了扱いに戻る
        path.write_bytes(original_bytes)
        status_res, status_code = loop.status(self.root)
        run_res, run_code = loop.run_once(self.root)
        self.assertEqual(
            (status_code, status_res["needs_reconcile"],
             run_code, run_res["executed"], run_res["needs_reconcile"]),
            (0, 0, 0, 0, 0))
        self.assertEqual(run_res["outcomes"][0]["outcome"], "already_done")
        dashboard = _load(self.dashboard)
        self.assertEqual(len(dashboard["overview"]["night_results"]), 1)

    def test_r01_broken_numeric_type_does_not_crash_reports(self):
        first = self.first_result()
        path = self.root / first["summary"]["artifact_ref"]
        data = _load(path)
        data["candidate_mean"] = "not-a-number"
        data["delta"] = True
        _save(path, data)
        result, code = loop.run_once(self.root)
        self.assertEqual((code, result["needs_reconcile"]), (3, 1))
        self.assertNotIn("not-a-number", self.morning.read_text(encoding="utf-8"))
        self.assertEqual(_load(self.dashboard)["overview"]["night_results"], [])

    # --- R02 ---
    def test_r02_distinct_inputs_unblock_child_and_store_depends_on(self):
        self.pair(use_same_data=False)
        result, code = loop.run_once(self.root)
        self.assertEqual(code, 0)
        self.assertEqual([o["outcome"] for o in result["outcomes"]],
                         ["done", "done"])
        ledger = Ledger(str(self.root / "private/ledger.sqlite"))
        parent_id = result["outcomes"][0]["task_id"]
        child_task = ledger.get_task(result["outcomes"][1]["task_id"])
        self.assertEqual(child_task["depends_on"], [parent_id])

    def test_r02_old_parent_cannot_release_child(self):
        self.pair(use_same_data=True)
        result, _ = loop.run_once(self.root, max_steps=1)
        self.assertEqual([o["outcome"] for o in result["outcomes"]],
                         ["done", "deferred_max_steps"])
        current = _load(self.data)
        current["folds"].pop()
        _save(self.data, current)
        plan, _ = loop.run_once(self.root, dry_run=True)
        result, _ = loop.run_once(self.root)
        self.assertEqual(plan["planned"][0]["action"], "invalid_input")
        self.assertEqual(plan["planned"][1]["action"], "waiting_dependency")
        self.assertEqual(result["outcomes"][0]["outcome"], "invalid_input")
        self.assertEqual(result["outcomes"][1]["outcome"], "waiting_dependency")
        self.assertFalse(result["outcomes"][1]["executed"])

    def test_r02_reconcile_parent_blocks_child_in_run_and_dry_run(self):
        self.pair(use_same_data=False)
        first, code = loop.run_once(self.root, max_steps=1)
        self.assertEqual(code, 0)
        parent_summary = first["outcomes"][0]["summary"]
        p_art = self.root / parent_summary["artifact_ref"]
        data = _load(p_art)
        data.update(candidate_mean=0.999, delta=0.449)
        _save(p_art, data)

        plan, plan_code = loop.run_once(self.root, dry_run=True)
        result, run_code = loop.run_once(self.root)
        self.assertEqual((plan_code, run_code), (3, 3))
        self.assertEqual(plan["planned"][0]["action"], "needs_reconcile")
        self.assertEqual(plan["planned"][1]["action"], "waiting_dependency")
        self.assertEqual(result["outcomes"][0]["outcome"], "needs_reconcile")
        self.assertEqual(result["outcomes"][1]["outcome"], "waiting_dependency")
        self.assertFalse(result["outcomes"][1]["executed"])

    # --- R03 ---
    def test_r03_return_to_first_input_restores_question_and_report(self):
        original = _load(self.data)
        first = self.first_result()
        changed = copy.deepcopy(original)
        changed["folds"][1]["candidate"] = 0.58
        _save(self.data, changed)
        second = self.first_result()
        _save(self.data, original)
        result, code = loop.run_once(self.root)
        body = self.morning.read_text(encoding="utf-8")
        self.assertEqual(
            (code, result["executed"], result["waiting_for_user"]), (0, 0, 1))
        self.assertIn(first["summary"]["artifact_ref"], body)
        self.assertNotIn(second["summary"]["artifact_ref"], body)
        # 再実行しても依頼が増えない
        again, again_code = loop.run_once(self.root)
        self.assertEqual((again_code, again["waiting_for_user"]), (0, 1))
        # Bの完了履歴は台帳に残る
        ledger = Ledger(str(self.root / "private/ledger.sqlite"))
        self.assertEqual(ledger.get_task(second["task_id"])["state"], "done")

    def test_r03_answered_review_is_not_reopened_and_new_question_not_reused(self):
        import hashlib
        from agent_large.airoute.execgate import mark_local
        from agent_large.kernel import TwoPhaseRunner

        original = _load(self.data)
        first = self.first_result()
        review_id = first["review_task_id"]
        # 回答済み (done) に正規の pin + confirmed 効果付きで遷移する
        ledger = Ledger(str(self.root / "private/ledger.sqlite"))
        ledger.transition(review_id, "ready")
        ledger.transition(review_id, "running")
        ev_file = self.root / "private/artifacts/answer.txt"
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_text("answered", encoding="utf-8")
        sha = hashlib.sha256(b"answered").hexdigest()
        pin = {
            "run_id": f"{review_id}@r1",
            "input_version": first["input_version"],
            "spec_hash": "review-spec",
            "required": [{"path": str(ev_file), "kind": "text", "min_size": 1}],
        }
        lease = ledger.acquire_lease(review_id, "test-worker", 600)
        runner = TwoPhaseRunner(ledger)
        fn = mark_local(lambda: {"ok": True})
        runner.register_local_builtin("run", fn)
        runner.run(review_id, first["input_version"], fn, lease=lease,
                   spec_hash="review-spec", local_only=True, pin=pin)
        ledger.transition(
            review_id, "done", lease=lease,
            evidence=[{"path": str(ev_file), "kind": "text",
                       "verified": True, "sha256": sha, "size": 8,
                       "task_id": review_id, "run_id": pin["run_id"],
                       "attempt_no": 1,
                       "input_version": first["input_version"],
                       "spec_hash": "review-spec"}])
        ledger.release_lease(lease)
        # B -> A に戻しても回答済みは開き直さない
        changed = copy.deepcopy(original)
        changed["folds"][1]["candidate"] = 0.58
        _save(self.data, changed)
        self.first_result()
        _save(self.data, original)
        res_back, code = loop.run_once(self.root)
        self.assertEqual((code, res_back["waiting_for_user"]), (0, 0))
        self.assertEqual(ledger.get_task(review_id)["state"], "done")
        # 質問文を変更したら旧回答を流用せず新しい確認依頼を作る
        goals = _load(self.goals)
        goals["goals"][0]["steps"][1]["question"] = "別の観点で再確認するか"
        _save(self.goals, goals)
        res_q, code_q = loop.run_once(self.root)
        self.assertEqual((code_q, res_q["waiting_for_user"]), (0, 1))
        self.assertIn("別の観点で再確認するか",
                      self.morning.read_text(encoding="utf-8"))

    # --- R04 ---
    def test_r04_each_task_keeps_its_verification_record(self):
        self.pair(use_same_data=True)
        result, code = loop.run_once(self.root)
        self.assertEqual((code, result["done"]), (0, 2))
        paths = []
        for outcome in result["outcomes"]:
            path = self.root / outcome["summary"]["verification_ref"]
            paths.append(path)
            rec = _load(path)
            self.assertEqual(rec["task_id"], outcome["task_id"])
            self.assertEqual(rec["input_version"], outcome["input_version"])
            self.assertTrue(rec["run_id"])
            self.assertGreaterEqual(rec["attempt_no"], 1)
            self.assertTrue(rec["spec_hash"])
            self.assertEqual(rec["artifact_ref"],
                             outcome["summary"]["artifact_ref"])
        self.assertEqual(len(set(paths)), 2)

    def test_r04_interrupted_verification_is_restored_or_reported(self):
        original_write = loop._atomic_write

        def interrupt_receipt(path, data):
            if path.name == "verification.json":
                raise OSError("test receipt write failure")
            return original_write(path, data)

        with patch.object(loop, "_atomic_write", side_effect=interrupt_receipt):
            first, code = loop.run_once(self.root)
        self.assertEqual((code, first["executed"]), (3, 1))
        self.assertNotIn("を保存しました", self.morning.read_text(encoding="utf-8"))
        result, code = loop.run_once(self.root)
        self.assertEqual(result["executed"], 0)
        if code == 3:
            self.assertNotIn("を保存しました", self.morning.read_text(encoding="utf-8"))
            return
        self.assertEqual(code, 0)
        outcome = result["outcomes"][0]
        path = self.root / outcome["summary"]["verification_ref"]
        self.assertTrue(path.is_file())
        self.assertEqual(_load(path)["task_id"], outcome["task_id"])

    def test_r04_legacy_verification_without_run_id_not_reassigned(self):
        first = self.first_result()
        path = self.root / first["summary"]["verification_ref"]
        rec = _load(path)
        rec.pop("run_id", None)
        rec.pop("attempt_no", None)
        _save(path, rec)
        res, code = loop.run_once(self.root)
        self.assertEqual((code, res["needs_reconcile"]), (3, 1))
        self.assertNotIn("を保存しました", self.morning.read_text(encoding="utf-8"))

    # --- R05 ---
    def test_r05_retry_limit_and_terminal_state(self):
        with patch.object(
                loop, "_write_artifact",
                side_effect=OSError("test write failure")) as write:
            for _ in range(7):
                result, _ = loop.run_once(self.root)
        self.assertIn(result["outcomes"][0]["outcome"],
                      {"attempts_exhausted", "failed"})
        state, _ = loop.status(self.root)
        self.assertEqual(
            (write.call_count, state["running"]), (loop.MAX_ATTEMPTS, 0))

    # --- R08 ---
    def test_r08_missing_report_link_is_repaired(self):
        self.first_result()
        self.assertTrue(self.morning.is_symlink())
        body = self.morning.read_bytes()
        self.morning.unlink()
        _, code = loop.run_once(self.root)
        state, _ = loop.status(self.root)
        missing = [row["path"] for row in state["reports"]
                   if not (self.root / row["path"]).is_file()]
        self.assertEqual((code, missing, self.morning.is_file()), (0, [], True))
        self.assertEqual(self.morning.read_bytes(), body)

    def test_r08_does_not_overwrite_different_regular_file(self):
        self.first_result()
        self.morning.unlink()
        self.morning.write_text("user manual note", encoding="utf-8")
        with self.assertRaises(PublishError):
            publish_set(
                self.morning.parent,
                {"digest-morning.md": b"# generated\n"},
                only_if_changed=True)
        self.assertEqual(
            self.morning.read_text(encoding="utf-8"), "user manual note")

    # --- R09 ---
    def test_r09_invalid_input_code_matches_readme(self):
        data = _load(self.data)
        data["folds"].append(data["folds"][0])
        _save(self.data, data)
        plan, preview_code = loop.run_once(self.root, dry_run=True)
        result, run_code = loop.run_once(self.root)
        self.assertEqual(
            (plan["planned"][0]["action"], result["outcomes"][0]["outcome"]),
            ("invalid_input", "invalid_input"))
        self.assertEqual((preview_code, run_code), (2, 2))

    def test_r09_overflow_is_a_structured_input_error(self):
        text = json.dumps(_load(self.data))
        self.assertIn("0.48", text)
        self.data.write_text(text.replace("0.48", "1e400", 1), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "agent_large", "run", "--once",
             "--json", "--root", str(self.root)],
            cwd=ROOT,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIsInstance(json.loads(proc.stdout), dict)
        self.assertNotIn("Traceback", proc.stderr)

    def test_r09_empty_stopped_queue_still_reports_stop(self):
        _save(self.goals, {"goals": []})
        _save(self.root / "private/disabled.json",
              {"all": True, "domains": [], "reason": "maintenance"})
        self.assertEqual(
            (loop.run_once(self.root)[1], loop.status(self.root)[1]), (3, 3))

    def test_r09_priority_order_preserves_individual_reasons(self):
        code, reasons = loop._compute_exit(
            [{"outcome": "failed"}, {"outcome": "invalid_input"},
             {"outcome": "disabled"}],
            disabled={"all": True}, needs_reconcile=1)
        self.assertEqual(code, 3)
        self.assertEqual(
            set(reasons),
            {"execution_failed", "invalid_input", "disabled", "needs_reconcile"})
        code2, reasons2 = loop._compute_exit(
            [{"outcome": "failed"}, {"outcome": "invalid_input"}],
            disabled={"all": False}, needs_reconcile=0)
        self.assertEqual(code2, 2)
        self.assertEqual(set(reasons2), {"execution_failed", "invalid_input"})

    # --- R12 ---
    def test_r12_multiple_review_questions_are_registered_independently(self):
        goals = _load(self.goals)
        steps = goals["goals"][0]["steps"]
        steps.append(dict(steps[1], step_id="review2",
                          question="追加で分割を確認するか"))
        _save(self.goals, goals)
        result, code = loop.run_once(self.root)
        self.assertEqual((code, result["waiting_for_user"]), (0, 2))
        body = self.morning.read_text(encoding="utf-8")
        self.assertIn("追加で分割を確認するか", body)
        self.assertIn("悪化したfoldのデータ構成を調べるか", body)
        again, again_code = loop.run_once(self.root)
        self.assertEqual((again_code, again["waiting_for_user"]), (0, 2))


def _host_profile():
    return {
        "schema_version": 1, "revision": 0, "preference": "balanced",
        "allow_metered": False, "require_distinct_reviewer": False,
        "muse_only": True, "connections": {}, "candidates": {},
        "roles": {role: {"mode": "manual", "target": "@muse",
                         "effort": None, "on_unavailable": "ask"}
                  for role in ("design", "implementation", "review")},
    }


class WorkflowRegressions(_TempCase):
    def stage(self, prompt: str):
        _, rc = model_setup.run_operation(
            "apply", {"profile": _host_profile(), "expected_revision": 0},
            root=self.root)
        self.assertEqual(rc, 0)
        return model_setup.run_operation(
            "run-stage",
            {"role": "design", "job_id": "test-job", "prompt": prompt},
            root=self.root)

    def test_control_stepwise_resume(self):
        flow = StageWorkflow(_host_profile())
        for role in ("design", "implementation", "review"):
            out = flow.run_stage(role, role, job_id="j")
            self.assertEqual(out["reason_code"], "pending_host")
            resumed = flow.resume_host_result(out["request"]["request_id"], "済み")
            self.assertEqual(resumed["status"], "ok")

    def test_r06_prompt_is_not_a_status_code(self):
        out, code = self.stage("unknown_result の意味を説明して")
        self.assertEqual(code, 3)
        self.assertEqual((out["reason_code"], out["result"]["reason_code"]),
                         ("pending_host", "pending_host"))
        self.assertTrue(out["result"]["request"]["request_id"])

    def test_r06_store_error_is_not_a_host_handoff(self):
        with patch.object(
                StageWorkflow, "_pending_update",
                side_effect=OSError("write failed")):
            out, code = self.stage("設計する")
        self.assertNotEqual(code, 0)
        self.assertNotEqual(out["reason_code"], "pending_host")
        self.assertNotIn("muse_performs_stage_now", out.get("next_actions", []))

    def test_r06_real_unknown_result_does_not_instruct_resend(self):
        out, code = model_setup._workflow_outcome(
            {}, {"status": "held", "reason_code": "unknown_result"},
            _host_profile(), fallback_reason="unknown_result")
        self.assertEqual((code, out["reason_code"]), (3, "unknown_result"))
        self.assertIn("reconcile_before_any_resend", out["next_actions"])

    def test_r07_pipeline_continues_in_order_without_duplicate_requests(self):
        flow = StageWorkflow(_host_profile())
        prompts = dict(design="設計する", implementation="実装する", review="確認する")
        first = flow.run_pipeline(prompts, "j")
        r1 = first["stages"]["design"]["request"]["request_id"]
        self.assertEqual(flow.resume_host_result(r1, "設計済み")["status"], "ok")

        second = flow.run_pipeline(prompts, "j")
        self.assertEqual(second["reason_code"], "pending_host")
        r2 = second["stages"]["implementation"]["request"]["request_id"]
        self.assertEqual(
            second["stages"]["implementation"]["request"]["role"],
            "implementation")
        self.assertEqual(flow.resume_host_result(r2, "実装済み")["status"], "ok")

        third = flow.run_pipeline(prompts, "j")
        self.assertEqual(third["reason_code"], "pending_host")
        r3 = third["stages"]["review"]["request"]["request_id"]
        self.assertEqual(third["stages"]["review"]["request"]["role"], "review")
        self.assertEqual(flow.resume_host_result(r3, "確認済み")["status"], "ok")

        fourth = flow.run_pipeline(prompts, "j")
        self.assertEqual(fourth["status"], "ok")
        self.assertEqual(len({r1, r2, r3}), 3)
        # 単体 run_stage の重複防止は維持される
        dup = flow.run_stage(
            "design", "設計する", job_id="j", stage_id="design",
            input_digest=first["stages"]["design"]["request"]["input_digest"])
        self.assertEqual(dup["reason_code"], "stage_already_completed")

    def test_r07_parent_input_change_does_not_reuse_completion(self):
        flow = StageWorkflow(_host_profile())
        prompts = dict(design="設計v1", implementation="実装", review="確認")
        first = flow.run_pipeline(prompts, "j")
        r1 = first["stages"]["design"]["request"]["request_id"]
        self.assertEqual(flow.resume_host_result(r1, "設計v1済み")["status"], "ok")

        # 親工程(design)の入力が変わった場合は再利用せず design から再発行
        prompts_v2 = dict(design="設計v2", implementation="実装", review="確認")
        second = flow.run_pipeline(prompts_v2, "j")
        self.assertEqual(second["reason_code"], "pending_host")
        self.assertEqual(second["stages"]["design"]["request"]["role"], "design")
        self.assertNotEqual(
            second["stages"]["design"]["request"]["request_id"], r1)


class MetricRegressions(_TempCase):
    def setUp(self):
        super().setUp()
        self.queue = ROOT / "examples/work-queue.example.md"

    def test_r10_first_snapshot_and_sequence_are_unique_threads(self):
        state = self.root / "measurements.jsonl"
        read = collector.read_snapshots
        after_read = threading.Barrier(2)

        def synchronize_initial_reads(path):
            rows = read(path)
            if not rows:
                try:
                    after_read.wait(timeout=1)
                except threading.BrokenBarrierError:
                    pass
            return rows

        with patch.object(collector, "read_snapshots", synchronize_initial_reads):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(collector.record_snapshot, state,
                                queue_path=self.queue)
                    for _ in range(2)]
                for future in futures:
                    future.result(timeout=10)
        rows = read(state)
        self.assertEqual([(row["seq"], row["is_baseline"]) for row in rows],
                         [(1, True), (2, False)])

    def test_r10_first_snapshot_and_sequence_are_unique_processes(self):
        state = self.root / "proc-measurements.jsonl"
        code = (
            "import sys; from agent_large.metrics import collector; "
            "collector.record_snapshot(sys.argv[1], queue_path=sys.argv[2])"
        )
        env = dict(os.environ, PYTHONPATH=str(ROOT),
                   PYTHONDONTWRITEBYTECODE="1")
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", code, str(state), str(self.queue)],
                cwd=ROOT, env=env, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)
            for _ in range(2)
        ]
        for p in procs:
            _, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0, err)
        rows = collector.read_snapshots(state)
        self.assertEqual([(row["seq"], row["is_baseline"]) for row in rows],
                         [(1, True), (2, False)])

    def assert_rejected(self, key: str, value):
        path = self.root / "metrics.json"
        state = self.root / "kpi-state.jsonl"
        _save(path, {key: value})
        with self.assertRaises(ValueError):
            collector.record_snapshot(
                state, queue_path=self.queue,
                **collector.load_kpi_inputs(path))
        self.assertFalse(state.exists())

    def test_r11_negative_and_invalid_kpi_values_are_rejected(self):
        self.assert_rejected("nightly_counted", [-1, 0])
        self.assert_rejected("nightly_counted", [True])
        self.assert_rejected("nightly_counted", [1.5])
        self.assert_rejected("start_latencies_sec", [-3, -1])
        self.assert_rejected("start_latencies_sec", [True])
        self.assert_rejected("safety_counters", {"危険な二重実行": -3})
        self.assert_rejected("safety_counters", {"危険な二重実行": False})
        self.assert_rejected("safety_counters", {"危険な二重実行": 0.5})
        with self.assertRaises(ValueError):
            kpi.aggregate_kpi(start_latencies_sec=[float("nan")])
        with self.assertRaises(ValueError):
            kpi.aggregate_kpi(start_latencies_sec=[float("inf")])

    def test_r11_observed_zero_is_distinguished_from_unmeasured(self):
        unmeasured = kpi.aggregate_kpi()
        self.assertIsNone(unmeasured.get("危険な二重実行").value)
        self.assertIsNone(unmeasured.get("着手遅延中央値").value)
        self.assertIsNone(unmeasured.get("夜間検証済み成果(直近7夜平均)").value)
        measured = kpi.aggregate_kpi(
            nightly_counted=[0], start_latencies_sec=[0],
            safety_counters={"危険な二重実行": 0})
        self.assertEqual(measured.get("危険な二重実行").value, 0)
        self.assertEqual(measured.get("着手遅延中央値").value, 0.0)
        self.assertEqual(
            measured.get("夜間検証済み成果(直近7夜平均)").value, 0.0)


if __name__ == "__main__":
    unittest.main()
