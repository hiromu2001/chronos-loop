"""Chronos-Loop レビュー R05-R08 の回帰試験（T19-T22, T25-T27 含む）。

外部送信・課金・公開は行わない。実行器はすべてローカルのモック。
"""
from agent_large.airoute.execgate import mark_local
import json
import multiprocessing as mp
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, time
from pathlib import Path

from agent_large.airoute import (DialogueEngine, DialogueHeld, Participant,
                                 ResourcePool, Router, default_policy)
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.memory import FourTierMemory, ImmutableViolation, StaleEpoch
from agent_large.observe import NocturnalOrchestrator, SleepWindow
from agent_large.publish.extractor import extract_clean
from agent_large.publish.package import build_public_package, publish, PublishRefused
from agent_large.safety import ApprovalTokenStore, KillSwitch
from agent_large.ui.live import dashboard_from_queue


OP = ("public", "x", "publish", "op-1")  # 外部操作の明示的な操作ID
SPEC = "spec-publish-v1"  # 外部操作の操作仕様 (必須)


def _append_many(root, prefix, count):
    mem = FourTierMemory(root)
    for i in range(count):
        mem.append_episode(f"{prefix}-{i}", record_id=f"{prefix}-{i}")
        mem.set_canonical(f"{prefix}-key", i, epoch=i + 1)


class R05ApprovalAndRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.t = 100.0
        self.clock = lambda: self.t
        self.db = Ledger(str(self.root / "db.sqlite"), clock=self.clock)
        self.db.create_task("x", "集計", "research")
        self.runner = TwoPhaseRunner(self.db, clock=self.clock)
        self.calls = []

    def _lease(self):
        # 外部操作は元資源のリースと操作仕様が必須 (Astra第5回 C-1)
        return self.db.acquire_lease("res-x", "w1", 10000, now=self.t)

    def work(self):
        self.calls.append("work")
        return {"id": "ok"}

    def test_t20_duplicate_does_not_consume_second_approval(self):
        store = ApprovalTokenStore(self.root / "approvals")
        action = {"action": "publish", "destination": "public",
                  "payload": {"v": 1}}
        lease = self._lease()
        for _ in range(2):
            token = store.issue_for_action(action, "公開", now=self.t)
            self.runner.run("x", "v", self.work, gate_action=action,
                            approval_store=store, approval_token=token,
                            operation_key=OP, lease=lease, spec_hash=SPEC)
        self.assertEqual(self.calls, ["work"])
        self.assertEqual(store.pending_count(now=self.t), 1)

    def test_destination_swap_and_expired_do_not_consume(self):
        store = ApprovalTokenStore(self.root / "approvals")
        action = {"action": "publish", "destination": "public",
                  "payload": {"v": 1}}
        token = store.issue_for_action(action, "公開", now=self.t)
        swapped = dict(action, destination="other")
        out = self.runner.run("x", "v", self.work, gate_action=swapped,
                              approval_store=store, approval_token=token)
        self.assertEqual(out["status"], "gate_hold")
        self.assertEqual(self.calls, [])
        self.assertEqual(store.pending_count(now=self.t), 1)
        # 期限切れも消費・実行しない
        self.t += 7200
        out = self.runner.run("x", "v", self.work, gate_action=action,
                              approval_store=store, approval_token=token)
        self.assertEqual(out["status"], "gate_hold")
        self.assertEqual(self.calls, [])

    def test_concurrent_duplicate_consumes_once(self):
        store = ApprovalTokenStore(self.root / "approvals")
        action = {"action": "publish", "destination": "public",
                  "payload": {"v": 1}}
        tokens = [store.issue_for_action(action, "公開", now=self.t)
                  for _ in range(4)]
        lease = self._lease()

        def run_one(tok):
            runner = TwoPhaseRunner(
                Ledger(str(self.root / "db.sqlite"), clock=self.clock),
                clock=self.clock)
            runner.run("x", "v", self.work, gate_action=action,
                       approval_store=store, approval_token=tok,
                       operation_key=OP, lease=lease, spec_hash=SPEC)

        threads = [threading.Thread(target=run_one, args=(t,))
                   for t in tokens]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(self.calls, ["work"])
        self.assertEqual(store.pending_count(now=self.t), 3)

    def test_t19_required_model_not_in_chain_holds_without_calls(self):
        router = Router(default_policy(),
                        executor=mark_local(lambda spec, prompt: self.calls.append(spec.key)),
                        clock=self.clock)
        out = router.run("review", task_kind="standard_coding_tests",
                         crossing=True)
        self.assertTrue(out.status == "held" or out.used_model == "tier1")
        self.assertNotIn("sonnet", self.calls)

    def test_locked_required_model_not_called_at_zero_cost(self):
        pool = ResourcePool([{"name": "tier1", "remaining_pct": 90,
                              "locked": True}], clock=self.clock)
        router = Router(default_policy(), pool=pool,
                        executor=mark_local(
                            lambda spec, prompt: self.calls.append(spec.key) or "ok"),
                        clock=self.clock)
        out = router.run("review", task_kind="crossing_pre_review",
                         crossing=True, cost_pct=0.0)
        self.assertEqual(out.status, "held")
        self.assertEqual(self.calls, [])

    def test_router_without_executor_does_not_consume_approval(self):
        store = ApprovalTokenStore(self.root / "approvals")
        action = {"action": "publish", "destination": "public",
                  "payload": {"v": 1}}
        token = store.issue_for_action(action, "公開", now=self.t)
        router = Router(default_policy(), executor=None, clock=self.clock)
        out = router.run("review", gate_action=action,
                         approval_store=store, approval_token=token)
        self.assertNotEqual(out.status, "ok")
        self.assertEqual(store.pending_count(now=self.t), 1)

    def test_dialogue_locked_participant_not_called(self):
        pool = ResourcePool([{"name": "tier1", "remaining_pct": 90,
                              "locked": True}], clock=self.clock)
        engine = DialogueEngine(
            mark_local(lambda p, prompt: self.calls.append(p.name) or "ok"),
            pool=pool, clock=self.clock)
        participants = [Participant("a", model_key="tier1", role="designer"),
                        Participant("b", model_key="tier2", role="critic")]
        with self.assertRaises(DialogueHeld):
            engine.run("topic", participants, rounds=1)
        self.assertEqual(self.calls, [])


class R06StopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.win = SleepWindow(time(22), time(6))

    def test_fullauto_stops_automatic_but_not_manual_check(self):
        ks = KillSwitch(self.root)
        ks.trip("fullauto", reason="停止")
        self.assertFalse(ks.check("dev", fullauto=True)[0])
        self.assertFalse(ks.check_automatic("dev")[0])
        self.assertTrue(ks.check("dev")[0])  # 手動読取・復旧は残す

    def test_generation_is_monotonic_across_clear(self):
        ks = KillSwitch(self.root)
        ks.trip("domain", "dev", reason="a")
        first = ks.generation()
        ks.clear("domain", "dev", expected_generation=first)
        ks.trip("domain", "dev", reason="b")
        self.assertGreater(ks.generation(), first)

    def test_nocturnal_failure_trips_common_killswitch(self):
        state = self.root / "night.json"
        night = NocturnalOrchestrator(self.win, str(state))
        night.report_failure(datetime(2030, 1, 1, 23), "dev", "test")
        self.assertFalse(KillSwitch(self.root).check("dev")[0])
        self.assertFalse(night.is_domain_enabled("dev"))
        # 明示確認と期待世代でのみ解除
        self.assertFalse(night.reenable("dev", confirmed=False))
        self.assertFalse(night.reenable("dev", confirmed=True))
        self.assertTrue(night.reenable(
            "dev", confirmed=True,
            expected_generation=KillSwitch(self.root).generation()))
        self.assertTrue(night.is_domain_enabled("dev"))

    def test_t27_corrupt_stop_state_fails_closed_and_is_preserved(self):
        state = self.root / "night.json"
        night = NocturnalOrchestrator(self.win, str(state))
        night.report_failure(datetime(2030, 1, 1, 23), "dev", "test")
        state.write_text("{", encoding="utf-8")
        restored = NocturnalOrchestrator(self.win, str(state))
        self.assertFalse(restored.is_domain_enabled("dev"))
        self.assertFalse(restored.is_domain_enabled("other"))
        report = restored.morning_report(datetime(2030, 1, 2, 6, 5))
        self.assertTrue(report["state_corrupt"])
        self.assertEqual(report["top_alerts"][0]["reason"],
                         "night_state_corrupt")
        # 破損内容は上書きされず、明示解除で退避される
        self.assertEqual(state.read_text(encoding="utf-8"), "{")
        self.assertFalse(restored.clear_corrupt_state(confirmed=False))
        self.assertTrue(restored.clear_corrupt_state(confirmed=True))
        self.assertTrue(list(self.root.glob("night.json.corrupt-*")))


class R07MemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "mem"

    def test_t21_stale_writer_rejected(self):
        a, b = FourTierMemory(self.root), FourTierMemory(self.root)
        a.set_canonical("k", "new", epoch=2)
        with self.assertRaises(StaleEpoch):
            b.set_canonical("k", "old", epoch=1)
        self.assertEqual(FourTierMemory(self.root).get_canonical("k"), "new")

    def test_t26_stale_append_keeps_chain(self):
        a, b = FourTierMemory(self.root), FourTierMemory(self.root)
        a.append_episode("one", record_id="a")
        b.append_episode("two", record_id="b")
        opened = FourTierMemory(self.root)
        self.assertTrue(opened.verify_episodic_chain())
        self.assertEqual(opened.get_episode("a").text, "one")
        self.assertEqual(opened.get_episode("b").text, "two")

    def test_separate_keys_not_lost(self):
        a, b = FourTierMemory(self.root), FourTierMemory(self.root)
        a.set_canonical("k1", 1, epoch=1)
        b.set_canonical("k2", 2, epoch=1)
        opened = FourTierMemory(self.root)
        self.assertEqual(opened.get_canonical("k1"), 1)
        self.assertEqual(opened.get_canonical("k2"), 2)

    def test_corrupt_file_not_overwritten_with_empty(self):
        mem = FourTierMemory(self.root)
        mem.set_canonical("k", "v", epoch=1)
        (self.root / "canonical.json").write_text("{", encoding="utf-8")
        with self.assertRaises(ImmutableViolation):
            FourTierMemory(self.root)
        with self.assertRaises(ImmutableViolation):
            mem.set_canonical("k2", "v2", epoch=1)
        self.assertEqual(
            (self.root / "canonical.json").read_text(encoding="utf-8"), "{")

    def test_multiprocess_append_50_each(self):
        ctx = mp.get_context("fork")
        procs = [ctx.Process(target=_append_many,
                             args=(str(self.root), prefix, 50))
                 for prefix in ("pa", "pb")]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(60)
            self.assertEqual(proc.exitcode, 0)
        opened = FourTierMemory(self.root)
        self.assertTrue(opened.verify_episodic_chain())
        for prefix in ("pa", "pb"):
            for i in (0, 49):
                self.assertEqual(
                    opened.get_episode(f"{prefix}-{i}").text, f"{prefix}-{i}")
            self.assertEqual(opened.get_canonical(f"{prefix}-key"), 49)


class R08PublishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _write(self, rel, text="sample\n"):
        path = self.root / "src" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_t22_and_operational_files_excluded(self):
        self._write("README.md", "keep\n")
        for rel in ("agent-large-live/digest-morning.md",
                    "agent-large-live/digest-evening.md",
                    "digest-morning.md", "digest-evening.md",
                    "work-queue.md",
                    "agent-large-shadow/work-queue.replica.md",
                    "mem/canonical.json",
                    "ledger.sqlite-wal", "ledger.sqlite-shm",
                    "ledger.sqlite-journal", "ledger.db-wal",
                    "ledger.sqlite3-shm"):
            self._write(rel)
        result = extract_clean(self.root / "src", self.root / "clean")
        kept = {f["path"] for f in result.files}
        self.assertIn("README.md", kept)
        for rel in kept:
            self.assertNotIn("digest-", rel)
            self.assertNotIn("work-queue", rel)
            self.assertNotIn("canonical.json", rel)
            self.assertFalse(rel.endswith(("-wal", "-shm", "-journal")), rel)
        manifest = json.loads(
            (self.root / "clean" / "EXTRACTION_MANIFEST.json")
            .read_text(encoding="utf-8"))
        self.assertNotIn("excluded", manifest)
        self.assertNotIn("work-queue", json.dumps(manifest))

    def test_gitignore_matches_exclusions(self):
        repo = Path(__file__).resolve().parents[1]
        for rel in ("agent-large-live/digest-morning.md", "work-queue.md",
                    "agent-large-shadow/work-queue.replica.md",
                    "mem/canonical.json", "ledger.sqlite-wal",
                    "ledger.sqlite-shm"):
            proc = subprocess.run(
                ["git", "-C", str(repo), "check-ignore", "--no-index", rel],
                capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 0, rel)

    def test_package_preserves_existing_readme_and_license(self):
        self._write("README.md", "# Existing\n")
        self._write("LICENSE", "Existing license text\n")
        result = build_public_package(self.root / "src", self.root / "pkg")
        self.assertEqual((self.root / "pkg" / "README.md")
                         .read_text(encoding="utf-8"), "# Existing\n")
        self.assertEqual((self.root / "pkg" / "LICENSE")
                         .read_text(encoding="utf-8"),
                         "Existing license text\n")
        self.assertTrue(result.scan.is_clean)

    def test_publish_still_refused(self):
        with self.assertRaises(PublishRefused):
            publish()

    def test_t25_warning_redaction(self):
        queue = self.root / "work-queue.md"
        queue.write_text("- bad | https://example.invalid/x",
                         encoding="utf-8")
        source = dashboard_from_queue(queue)["source"]
        self.assertTrue(source["warnings"])
        self.assertNotIn("example.invalid", str(source["warnings"]))
        self.assertNotIn(str(self.root), str(source))


if __name__ == "__main__":
    unittest.main()
