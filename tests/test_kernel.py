"""T1 核ループ KRN-01〜05 の試験。架空データ・一時ディレクトリのみ。

実行: cd ~/agent-workspace && python3 -I -m unittest discover -s tests -t . -p 'test_kernel.py' -v
"""
from agent_large.kernel.runner import NotApplied
import hashlib
import os
import sqlite3
import sys
import tempfile
import threading
import unittest

OPS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   ".."))
sys.path.insert(0, OPS)

from agent_large.kernel import (  # noqa: E402
    DagError, DefinitiveFailure, DuplicateTask, EvidenceRequired,
    InvalidTransition, LeaseRejected, Ledger, StaleEpochError,
    TaskNotFound, TwoPhaseRunner, arbitrate, blocked_by, compute_input_version,
    compute_ready, critical_path, deadline_urgency, decompose_goal, explain,
    next_goal_candidates, night_batch, parallel_branch_candidates,
    priority_score, refresh_ready, register_dag,
)

# R04: 模擬証拠は使わない。実ファイルを書いて検証を通す (KernelCase.good_evidence)


class KernelCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "ledger.db")
        self.now = [1_800_000_000.0]
        self.ledger = Ledger(self.db, clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def good_evidence(self, body=b"abc"):
        path = os.path.join(self.tmp.name, "out.txt")
        with open(path, "wb") as fh:
            fh.write(body)
        return [{"path": path, "sha256": hashlib.sha256(body).hexdigest(),
                 "size": len(body), "kind": "file", "verified": True}]

    def finish(self, task_id, body=b"abc"):
        """実行前に証拠仕様を固定してから done にする (P0-06)。"""
        attempt = 1 + len(self.ledger.list_evidence_records(task_id))
        name = "out-" + task_id.replace(":", "_") + ".txt"
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as fh:
            fh.write(body)
        # 安全側更新 (PRE-C02): pin だけでなく pin 対応の confirmed な
        # 実行記録が完了に必須。実行開始と同時に pin して実際に実行する。
        iv = f"iv{attempt}"
        TwoPhaseRunner(self.ledger, clock=lambda: self.now[0]).run(
            task_id, iv, lambda: {"ok": True}, spec_hash="sh",
            pin={"run_id": "r-" + task_id, "input_version": iv,
                 "spec_hash": "sh",
                 "required": [{"path": path, "kind": "file"}]})
        return self.ledger.transition(task_id, "done", evidence=[
            {"path": path, "sha256": hashlib.sha256(body).hexdigest(),
             "size": len(body), "kind": "file", "verified": True,
             "task_id": task_id, "run_id": "r-" + task_id,
             "attempt_no": attempt, "input_version": iv,
             "spec_hash": "sh"}])

    def snapshot(self):
        return (self.ledger.list_tasks(),
                [(e["seq"], e["hash"]) for e in self.ledger.list_events()],
                self.ledger.revision())


class TestLedger(KernelCase):
    def test_wal_mode(self):
        self.assertEqual(self.ledger.journal_mode(), "wal")

    def test_create_and_get_task(self):
        task = self.ledger.create_task("t1", "作業", domain="dev", cost=2.0)
        self.assertEqual(task["state"], "ready")
        self.assertEqual(self.ledger.get_task("t1")["title"], "作業")
        with self.assertRaises(TaskNotFound):
            self.ledger.get_task("nope")

    def test_duplicate_task_rejected(self):
        self.ledger.create_task("t1", "作業")
        with self.assertRaises(DuplicateTask):
            self.ledger.create_task("t1", "作業2")

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            self.ledger.create_task("t1", "x", state="bogus")
        with self.assertRaises(ValueError):
            self.ledger.create_task("t1", "x", cost=0)
        with self.assertRaises(ValueError):
            self.ledger.create_task("t1", "x", depends_on=["t1"])
        with self.assertRaises(ValueError):
            self.ledger.create_task("t1", "x", payload={"bad": object()})

    def test_hash_chain_and_tamper_detection(self):
        self.ledger.create_task("t1", "作業")
        self.ledger.transition("t1", "running")
        result = self.ledger.verify_chain()
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 2)
        # 台帳を直接改竄すると連鎖検証で検出される
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE events SET payload='{\"state\":\"done\"}' WHERE seq=1")
        conn.commit(); conn.close()
        broken = self.ledger.verify_chain()
        self.assertFalse(broken["ok"])
        self.assertEqual(broken["bad_seq"], 1)

    def test_transition_rules_and_evidence_gate(self):
        self.ledger.create_task("t1", "作業")
        with self.assertRaises(InvalidTransition):
            self.ledger.transition("t1", "done", evidence=self.good_evidence())
        self.ledger.transition("t1", "running")
        with self.assertRaises(EvidenceRequired):
            self.ledger.transition("t1", "done")  # 証拠なし完了禁止
        with self.assertRaises(EvidenceRequired):
            self.ledger.transition("t1", "done", evidence=[
                {"path": "x", "sha256": "a" * 64, "verified": False}])
        with self.assertRaises(EvidenceRequired):
            self.ledger.transition("t1", "done", evidence=[
                {"path": "x", "sha256": "short", "verified": True}])
        with self.assertRaises(EvidenceRequired):  # 実行前の固定なしでは完了不可
            self.ledger.transition("t1", "done", evidence=self.good_evidence())
        done = self.finish("t1")
        self.assertEqual(done["state"], "done")
        with self.assertRaises(InvalidTransition):
            self.ledger.transition("t1", "ready")  # done は終端

    def test_same_state_transition_is_idempotent_noop(self):
        self.ledger.create_task("t1", "作業")
        before = self.snapshot()
        self.ledger.transition("t1", "ready")
        self.assertEqual(self.snapshot(), before)

    def test_failed_can_retry(self):
        self.ledger.create_task("t1", "作業")
        self.ledger.transition("t1", "failed")
        self.assertEqual(self.ledger.transition("t1", "ready")["state"], "ready")

    def test_counts_by_state(self):
        self.ledger.create_task("a", "x")
        self.ledger.create_task("b", "y", state="held")
        counts = self.ledger.counts_by_state()
        self.assertEqual(counts["ready"], 1)
        self.assertEqual(counts["held"], 1)


class TestLease(KernelCase):
    def test_acquire_conflict_change_zero(self):
        lease = self.ledger.acquire_lease("t1", "worker-a", 60)
        self.assertEqual(lease.epoch, 1)
        before = self.snapshot()
        with self.assertRaises(LeaseRejected):
            self.ledger.acquire_lease("t1", "worker-b", 60)
        self.assertEqual(self.snapshot(), before)  # 競合拒否は変更0

    def test_renew_same_worker_keeps_epoch(self):
        first = self.ledger.acquire_lease("t1", "worker-a", 60)
        self.now[0] += 30
        renewed = self.ledger.acquire_lease("t1", "worker-a", 60)
        self.assertEqual(renewed.epoch, first.epoch)
        self.assertEqual(renewed.token, first.token)
        self.assertGreater(renewed.expires_at, first.expires_at)

    def test_epoch_monotonic_after_release_and_expiry(self):
        first = self.ledger.acquire_lease("t1", "worker-a", 60)
        self.ledger.release_lease(first)
        second = self.ledger.acquire_lease("t1", "worker-b", 60)
        self.assertEqual(second.epoch, 2)
        self.now[0] += 61  # 失効
        third = self.ledger.acquire_lease("t1", "worker-c", 60)
        self.assertEqual(third.epoch, 3)

    def test_old_epoch_write_rejected_change_zero(self):
        self.ledger.create_task("t1", "作業")
        old = self.ledger.acquire_lease("t1", "worker-a", 60)
        self.now[0] += 61
        self.ledger.acquire_lease("t1", "worker-b", 60)  # 世代交代
        before = self.snapshot()
        with self.assertRaises(StaleEpochError):
            self.ledger.transition("t1", "running", lease=old)
        self.assertEqual(self.snapshot(), before)  # 旧世代上書き防止・変更0
        self.assertEqual(self.ledger.get_task("t1")["state"], "ready")

    def test_expired_lease_write_rejected(self):
        self.ledger.create_task("t1", "作業")
        lease = self.ledger.acquire_lease("t1", "worker-a", 60)
        self.now[0] += 61
        with self.assertRaises(LeaseRejected):
            self.ledger.transition("t1", "running", lease=lease)

    def test_valid_lease_write_succeeds(self):
        self.ledger.create_task("t1", "作業")
        lease = self.ledger.acquire_lease("t1", "worker-a", 60)
        task = self.ledger.transition("t1", "running", lease=lease)
        self.assertEqual(task["state"], "running")
        event = self.ledger.list_events("t1")[-1]
        self.assertEqual(event["epoch"], lease.epoch)


class TestProjection(KernelCase):
    def test_projection_consistency_cycle(self):
        self.ledger.create_task("b-task", "後", domain="dev")
        self.ledger.create_task("a-task", "先|棒", domain="study",
                                deadline=self.now[0] + 3600)
        self.ledger.create_task("c-task", "待", state="held",
                                depends_on=["a-task"])
        path = os.path.join(self.tmp.name, "work-queue.md")
        info = self.ledger.write_projection(path)
        with open(path, "rb") as fh:
            data = fh.read()
        self.assertEqual(hashlib.sha256(data).hexdigest(), info["sha256"])
        self.assertTrue(self.ledger.verify_projection(path))
        # 投影に全タスクが載り、決定的（再生成でバイト一致）
        text = data.decode()
        for tid in ("a-task", "b-task", "c-task"):
            self.assertIn(tid, text)
        self.assertEqual(self.ledger.render_work_queue(), text)
        # 台帳が進むと投影は不一致になり、再生成で一致に戻る（修正B検査）
        self.ledger.transition("a-task", "running")
        self.assertFalse(self.ledger.verify_projection(path))
        self.ledger.write_projection(path)
        self.assertTrue(self.ledger.verify_projection(path))

    def test_verify_missing_projection(self):
        self.assertFalse(self.ledger.verify_projection(
            os.path.join(self.tmp.name, "missing.md")))


class TestConcurrency(KernelCase):
    def test_parallel_writes_keep_chain_intact(self):
        errors = []

        def worker(n):
            try:
                ledger = Ledger(self.db, clock=lambda: self.now[0])
                for i in range(10):
                    ledger.create_task(f"w{n}-{i}", "並行")
                    ledger.append_event("TEST", "tick", f"w{n}-{i}")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.ledger.list_tasks()), 40)
        chain = self.ledger.verify_chain()
        self.assertTrue(chain["ok"], chain)
        self.assertEqual(chain["count"], 80)

    def test_lease_race_exactly_one_winner(self):
        results = []

        def contender(n):
            ledger = Ledger(self.db, clock=lambda: self.now[0])
            try:
                ledger.acquire_lease("shared", f"worker-{n}", 60)
                results.append("won")
            except LeaseRejected:
                results.append("lost")

        threads = [threading.Thread(target=contender, args=(n,))
                   for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("won"), 1)
        self.assertEqual(results.count("lost"), 7)


GOAL = {
    "goal_id": "g1", "title": "目標", "domain": "dev",
    "steps": [
        {"step_id": "design", "title": "設計", "cost": 2.0},
        {"step_id": "build", "title": "実装", "depends_on": ["design"],
         "cost": 3.0},
        {"step_id": "test", "title": "試験", "depends_on": ["build"],
         "cost": 1.0},
    ],
    "branches": [
        {"step_id": "docs", "title": "文書先回り", "cost": 0.5},
    ],
    "follow_ups": [{"goal_id": "g2", "title": "次の目標", "expected_value": 5.0}],
}


class TestDag(KernelCase):
    def test_decompose_topo_order_and_branch(self):
        specs = decompose_goal(GOAL)
        ids = [s["task_id"] for s in specs]
        self.assertLess(ids.index("g1:design"), ids.index("g1:build"))
        self.assertLess(ids.index("g1:build"), ids.index("g1:test"))
        branch = [s for s in specs if s["task_id"] == "g1:docs"][0]
        self.assertTrue(branch["payload"]["branch"])

    def test_cycle_and_unknown_dependency(self):
        cyclic = {"goal_id": "g", "steps": [
            {"step_id": "a", "depends_on": ["b"]},
            {"step_id": "b", "depends_on": ["a"]}]}
        with self.assertRaises(DagError):
            decompose_goal(cyclic)
        unknown = {"goal_id": "g", "steps": [
            {"step_id": "a", "depends_on": ["ghost"]}]}
        with self.assertRaises(DagError):
            decompose_goal(unknown)

    def test_critical_path(self):
        result = critical_path(decompose_goal(GOAL))
        self.assertEqual(result["path"], ["g1:design", "g1:build", "g1:test"])
        self.assertEqual(result["total_cost"], 6.0)

    def test_register_refresh_ready_flow(self):
        specs = decompose_goal(GOAL)
        first = register_dag(self.ledger, specs)
        self.assertEqual(len(first["created"]), 4)
        again = register_dag(self.ledger, specs)  # 冪等: 二重起票しない
        self.assertEqual(again["created"], [])
        self.assertEqual(len(again["skipped"]), 4)
        tasks = self.ledger.list_tasks()
        self.assertEqual(compute_ready(tasks), ["g1:design", "g1:docs"])
        self.assertEqual(blocked_by(tasks)["g1:build"], ["g1:design"])
        # design 完了 -> build が昇格する
        self.ledger.transition("g1:design", "running")
        self.finish("g1:design")
        self.assertEqual(refresh_ready(self.ledger), ["g1:build"])
        self.assertIn("g1:build", compute_ready(self.ledger.list_tasks()))

    def test_next_goal_candidates(self):
        register_dag(self.ledger, decompose_goal(GOAL))
        candidates = next_goal_candidates(self.ledger.list_tasks(), [GOAL])
        kinds = {(c["kind"], c.get("task_id")) for c in candidates}
        self.assertIn(("next_step", "g1:design"), kinds)
        # 全工程完了 -> follow_up 候補が出る
        for tid in ("g1:design", "g1:build", "g1:test"):
            self.ledger.transition(tid, "running")
            self.finish(tid)
            refresh_ready(self.ledger)
        candidates = next_goal_candidates(self.ledger.list_tasks(), [GOAL])
        follow = [c for c in candidates if c["kind"] == "follow_up"]
        self.assertEqual(len(follow), 1)
        self.assertEqual(follow[0]["goal_id"], "g2")

    def test_new_goal_candidate_requires_prereqs(self):
        goal_b = {"goal_id": "gb", "title": "後続", "depends_on_goals": ["g1"],
                  "steps": [{"step_id": "s"}]}
        candidates = next_goal_candidates([], [GOAL, goal_b])
        new_goals = {c["goal_id"] for c in candidates if c["kind"] == "new_goal"}
        self.assertIn("g1", new_goals)
        self.assertNotIn("gb", new_goals)  # 前提未完了では起票候補にしない

    def test_parallel_branch_candidates(self):
        self.ledger.create_task("wait", "採点待ち", domain="comp",
                                state="blocked-limit")
        self.ledger.create_task("free", "独立作業", domain="study")
        self.ledger.create_task("same", "同分野", domain="comp")
        result = parallel_branch_candidates(self.ledger.list_tasks())
        self.assertEqual([r["task_id"] for r in result], ["free"])


class TestPriority(KernelCase):
    def task(self, tid, **kw):
        base = {"task_id": tid, "domain": "dev", "state": "ready",
                "deadline": None, "expected_value": 1.0,
                "burden_reduction": 1.0, "cost": 1.0}
        return base | kw

    def test_urgency_monotonic_and_overdue(self):
        now = self.now[0]
        self.assertEqual(deadline_urgency(None, now), 1.0)
        far = deadline_urgency(now + 30 * 24 * 3600, now)
        near = deadline_urgency(now + 3600, now)
        overdue = deadline_urgency(now - 3600, now)
        self.assertLess(far, 1.0)
        self.assertGreater(near, far)
        self.assertGreater(overdue, near)
        self.assertLessEqual(deadline_urgency(now - 365 * 24 * 3600, now), 20.0)

    def test_score_formula(self):
        now = self.now[0]
        task = self.task("t", deadline=now + 72 * 3600, expected_value=4.0,
                         burden_reduction=2.0, cost=2.0)
        # 緊急度1.0 × 期待4 × 負担削減2 ÷ コスト2 = 4
        self.assertAlmostEqual(priority_score(task, now), 4.0)
        info = explain(task, now)
        self.assertAlmostEqual(info["score"], 4.0)
        self.assertEqual(info["deadline_urgency"], 1.0)

    def test_arbitrate_constraints(self):
        now = self.now[0]
        tasks = [
            self.task("high", expected_value=10.0),
            self.task("mid", expected_value=5.0),
            self.task("low", expected_value=1.0),
            self.task("other-domain", domain="study", expected_value=8.0),
            self.task("not-ready", state="held", expected_value=99.0),
        ]
        plan = arbitrate(tasks, now=now, capacity=2)
        self.assertEqual([r["task_id"] for r in plan["dispatch"]],
                         ["high", "other-domain"])
        self.assertEqual(len(plan["deferred"]), 2)
        self.assertEqual(plan["excluded"][0]["task_id"], "not-ready")

        capped = arbitrate(tasks, now=now, domain_caps={"dev": 1})
        dev_selected = [r for r in capped["dispatch"] if r["domain"] == "dev"]
        self.assertEqual(len(dev_selected), 1)
        self.assertTrue(any("分野上限" in r["reason"]
                            for r in capped["deferred"]))

        budgeted = arbitrate(tasks, now=now, resource_budget=1.5)
        self.assertLessEqual(budgeted["total_cost"], 1.5)
        self.assertTrue(any("資源予算" in r["reason"]
                            for r in budgeted["deferred"]))

    def test_night_batch_skips_oversized(self):
        now = self.now[0]
        tasks = [
            self.task("big", expected_value=100.0, cost=10.0),
            self.task("small-a", expected_value=5.0, cost=2.0),
            self.task("small-b", expected_value=4.0, cost=2.0),
        ]
        result = night_batch(tasks, now=now, window_hours=5.0)
        self.assertEqual([r["task_id"] for r in result["batch"]],
                         ["small-a", "small-b"])
        self.assertEqual(result["used_hours"], 4.0)


class TestRunner(KernelCase):
    def setUp(self):
        super().setUp()
        self.runner = TwoPhaseRunner(self.ledger, clock=lambda: self.now[0])
        self.ledger.create_task("t1", "効果のある作業")

    def test_fingerprint_order_invariant(self):
        self.assertEqual(compute_input_version({"a": 1, "b": 2}),
                         compute_input_version({"b": 2, "a": 1}))
        self.assertNotEqual(compute_input_version({"a": 1}),
                            compute_input_version({"a": 2}))

    def test_duplicate_execution_prevented(self):
        calls = []
        first = self.runner.run("t1", {"v": 1},
                                lambda: calls.append(1) or {"ok": True})
        self.assertEqual(first["status"], "confirmed")
        self.assertTrue(first["executed"])
        second = self.runner.run("t1", {"v": 1},
                                 lambda: calls.append(2) or {"ok": False})
        self.assertEqual(second["status"], "duplicate_confirmed")
        self.assertFalse(second["executed"])
        self.assertEqual(calls, [1])  # 二重実行0
        self.assertEqual(second["result"], {"ok": True})
        # 入力が変われば新しい効果として実行される
        third = self.runner.run("t1", {"v": 2},
                                lambda: calls.append(3) or {"ok": True})
        self.assertEqual(third["status"], "confirmed")
        self.assertEqual(calls, [1, 3])

    def test_unknown_outcome_not_reexecuted_then_reconcile(self):
        applied = []

        def flaky():
            applied.append("effect")  # 効果は適用されたが応答が失われた
            raise RuntimeError("connection lost")

        result = self.runner.run("t1", "v1", flaky)
        self.assertEqual(result["status"], "unknown")
        retry = self.runner.run("t1", "v1", flaky)
        self.assertEqual(retry["status"], "needs_reconcile")
        self.assertEqual(applied, ["effect"])  # 成否不明では再実行しない
        reconciled = self.runner.reconcile(
            "t1", "v1", lambda: (len(applied) == 1, {"recovered": True}))
        self.assertEqual(reconciled["status"], "confirmed")
        self.assertEqual(reconciled["result"], {"recovered": True})
        again = self.runner.run("t1", "v1", flaky)
        self.assertEqual(again["status"], "duplicate_confirmed")
        self.assertEqual(applied, ["effect"])

    def test_reconcile_not_applied_allows_retry(self):
        def fail_unknown():
            raise RuntimeError("boom")

        # P0-01: 資源に束縛したリースつきの実行だけが未適用へ確定できる。
        old = self.ledger.acquire_lease("res1", "old", 10)
        self.runner.run("t1", "v1", fail_unknown, lease=old)
        self.now[0] += 100  # 元の保持者のリース失効
        new = self.ledger.acquire_lease("res1", "new", 60)
        # bare False は未適用の確定にならない。束縛済みの証明つきだけ failed。
        bare = self.runner.reconcile("t1", "v1", lambda: False, lease=new)
        self.assertEqual(bare["status"], "unknown")
        self.assertFalse(bare["reconciled"])
        eff = self.runner.get_effect("t1", "v1")
        unbound = self.runner.reconcile(
            "t1", "v1", lambda: NotApplied("original_terminated", "r1"),
            lease=new)
        self.assertFalse(unbound["reconciled"])  # 束縛なしの自己申告は通らない
        # 安全側更新 (P0-01 第4回): 外部操作は元処理の終了確認に加え、
        # 外部側で未適用であることの確認 (external_final_response) が必須。
        verified = TwoPhaseRunner(
            self.ledger, clock=lambda: self.now[0],
            proof_verifiers={"original_terminated": lambda p, row: True,
                             "external_final_response": lambda p, row: True})
        reconciled = verified.reconcile(
            "t1", "v1",
            lambda: NotApplied.for_effect("original_terminated", "r1", eff),
            lease=new)
        self.assertEqual(reconciled["status"], "failed")
        calls = []
        retry = self.runner.run("t1", "v1",
                                lambda: calls.append(1) or {"ok": True},
                                lease=new)
        self.assertEqual(retry["status"], "confirmed")
        self.assertEqual(calls, [1])
        self.assertEqual(retry["attempts"], 2)

    def test_definitive_failure_retryable(self):
        def fail():
            raise DefinitiveFailure("not applied")

        with self.assertRaises(DefinitiveFailure):
            self.runner.run("t1", "v1", fail)
        self.assertEqual(self.runner.get_effect("t1", "v1")["status"], "failed")
        result = self.runner.run("t1", "v1", lambda: {"ok": True})
        self.assertEqual(result["status"], "confirmed")

    def test_stale_epoch_confirm_rejected_dispatching_remains(self):
        lease = self.ledger.acquire_lease("t1", "worker-a", 60)
        applied = []

        def effect():
            applied.append(1)
            self.now[0] += 61  # 実行中にリース失効・世代交代
            self.ledger.acquire_lease("t1", "worker-b", 60)
            return {"ok": True}

        with self.assertRaises(LeaseRejected):
            self.runner.run("t1", "v1", effect, lease=lease)
        self.assertEqual(applied, [1])
        self.assertEqual(self.runner.get_effect("t1", "v1")["status"], "dispatching")
        # 新世代が照合して確定できる（再実行なし）
        new_lease = self.ledger.acquire_lease("t1", "worker-b", 60)
        reconciled = self.runner.reconcile("t1", "v1", lambda: True,
                                           lease=new_lease)
        self.assertEqual(reconciled["status"], "confirmed")
        self.assertEqual(applied, [1])

    def test_reconcile_missing_effect_raises(self):
        with self.assertRaises(Exception):
            self.runner.reconcile("t1", "never", lambda: True)

    def test_non_jsonable_result_becomes_unknown(self):
        result = self.runner.run("t1", "v1", lambda: object())
        self.assertEqual(result["status"], "unknown")

    def test_dispatching_recorded_before_effect_runs(self):
        seen = {}

        def effect():
            record = self.runner.get_effect("t1", "v1")
            seen["status_during"] = record["status"]
            return {"ok": True}

        self.runner.run("t1", "v1", effect)
        self.assertEqual(seen["status_during"], "dispatching")  # intent->dispatching確定後に実行


if __name__ == "__main__":
    unittest.main()
