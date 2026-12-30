"""Astra必須修正 P0-08 停止制御の統一: 不正JSON・null・配列・読取不能・競合。"""
import os
import tempfile
import threading
import unittest
from datetime import time as dtime
from pathlib import Path

from agent_large import local_loop
from agent_large.observe.nocturnal import NocturnalOrchestrator, SleepWindow
from agent_large.safety.killswitch import KillSwitch


class KillSwitchFormatsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ks = KillSwitch(self.root)

    def test_every_malformed_stop_file_stops(self):
        for body in ("null", "[]", "[1]", "42", "true", '"stop"', "{broken", ""):
            with self.subTest(body=body):
                (self.root / "DISABLED").write_text(body)
                ok, reason = self.ks.check()
                self.assertFalse(ok)
                ok, _ = self.ks.check_automatic("research")
                self.assertFalse(ok)
                summary = self.ks.summary()
                self.assertTrue(summary["all"])
                self.assertTrue(summary["unreadable"])
                (self.root / "DISABLED").unlink()

    def test_non_dict_domain_and_skill_and_fullauto_files_stop(self):
        for name, args in (("DISABLED.domain.research", ("research", "")),
                           ("DISABLED.skill.s1", ("", "s1"))):
            (self.root / name).write_text("null")
            ok, _ = self.ks.check(*args)
            self.assertFalse(ok, name)
            (self.root / name).unlink()
        (self.root / "DISABLED.fullauto").write_text("[]")
        self.assertFalse(self.ks.check_automatic()[0])
        self.assertTrue(self.ks.check()[0])  # 手動の読取・復旧は止めない

    def test_unreadable_stop_file_stops(self):
        path = self.root / "DISABLED"
        path.mkdir()  # 読めない (ファイルではない) 停止ファイル
        self.assertFalse(self.ks.check()[0])
        self.assertTrue(self.ks.summary()["all"])

    def test_clear_with_generation_does_not_remove_newer_stop(self):
        self.ks.trip("global", reason="first")
        first = self.ks.generation()
        self.assertTrue(self.ks.clear("global", expected_generation=first))
        self.ks.trip("global", reason="second")
        self.assertGreater(self.ks.generation(), first)
        # 古い世代の解除は新しい停止を消さない
        self.assertFalse(self.ks.clear("global", expected_generation=first))
        self.assertFalse(self.ks.check()[0])

    def test_trip_and_clear_race_leaves_consistent_state(self):
        barrier = threading.Barrier(8)
        errors = []

        def worker(i):
            try:
                barrier.wait(10)
                for _ in range(20):
                    if i % 2:
                        self.ks.trip("domain", "research", reason=f"t{i}")
                    else:
                        gen = self.ks.generation()
                        if gen:
                            self.ks.clear("domain", "research",
                                          expected_generation=gen)
            except Exception as exc:  # noqa
                errors.append(exc)
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        # どちらの結果でも、読めない中間状態は残らない
        ok, _ = self.ks.check("research")
        rec = self.ks.status()
        self.assertEqual(ok, not rec)
        for r in rec:
            self.assertFalse(r.get("unreadable"))

    def test_restart_keeps_stop(self):
        self.ks.trip("global", reason="restart")
        again = KillSwitch(self.root)
        self.assertFalse(again.check()[0])


class DependencyReleaseStopTest(unittest.TestCase):
    def test_stopped_or_unreadable_stop_blocks_release(self):
        from agent_large.kernel import Ledger, refresh_ready
        with tempfile.TemporaryDirectory() as tmp:
            led = Ledger(str(Path(tmp) / "l.db"))
            led.create_task("a", "a")
            led.create_task("b", "b", depends_on=["a"], state="scheduled")
            import sqlite3
            conn = sqlite3.connect(str(Path(tmp) / "l.db"))
            conn.execute("UPDATE tasks SET state='done' WHERE task_id='a'")
            conn.commit()
            conn.close()
            ks = KillSwitch(Path(tmp) / "stop")
            (Path(tmp) / "stop").mkdir()
            (Path(tmp) / "stop" / "DISABLED.fullauto").write_text("null")
            self.assertEqual(refresh_ready(led, killswitch=ks), [])
            self.assertEqual(led.get_task("b")["state"], "scheduled")
            (Path(tmp) / "stop" / "DISABLED.fullauto").unlink()
            self.assertEqual(refresh_ready(led, killswitch=ks), ["b"])


class LocalLoopUsesCommonStopTest(unittest.TestCase):
    def test_common_stop_files_merge_into_local_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            private = local_loop._paths(root)["disabled"].parent
            private.mkdir(parents=True)
            self.assertFalse(local_loop._load_disabled(root)["all"])
            (private / "DISABLED").write_text("null")
            disabled = local_loop._load_disabled(root)
            self.assertTrue(disabled["all"])
            self.assertTrue(disabled["corrupt"])
            (private / "DISABLED").unlink()
            KillSwitch(private).trip("domain", "research", reason="x")
            disabled = local_loop._load_disabled(root)
            self.assertIn("research", disabled["domains"])
            self.assertFalse(disabled["all"])


class NocturnalStopTest(unittest.TestCase):
    def test_invalid_domain_name_is_not_treated_as_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl = NocturnalOrchestrator(SleepWindow(dtime(22, 0), dtime(6, 0)),
                                        state_path=str(Path(tmp) / "night.json"))
            self.assertNotEqual(ctl.stop_reason("bad name/../x"), "")
            self.assertEqual(ctl.stop_reason("research"), "")
            (Path(tmp) / "DISABLED").write_text("null")
            self.assertNotEqual(ctl.stop_reason("research"), "")


if __name__ == "__main__":
    unittest.main()
