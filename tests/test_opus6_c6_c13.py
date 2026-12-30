"""Opus第6回事前監査の残件 OPUS6-C6〜C13 の反例再現・回帰試験。

外部AIへの送信・課金・実CLI実行・ネットワークは行わない。一時ディレクトリと
模擬の実行器だけ。各件とも、修正前に落ちる反例を先に置き、修正後に通す。

- C6  旧完了の再検証が、pin 束縛操作の試行番号・入力版・仕様ハッシュ・状態・
      所属タスクを照合する (Astra第6回追随 C-4 で対応済み。追加の反例で固定)。
- C7  ``tests`` の信頼登録は試験ランナーとして起動したプロセスに限る。
- C8  ``running_under_test_runner`` の部分一致をやめる。
- C9  未適用証拠の検証器は信頼済みモジュールで定義された関数だけ登録できる。
- C10 同一工程の並行実行をプロセス・インスタンスをまたいで拒否する。
- C11 参照実装の監視記録を、子プロセスの外 (親) へ即時送出して照合する。
- C12 R10: 切替後に停止して残るリンク・旧形式ファイルの並存を回収する。
- C13 元台帳・ハーネスDBを開く URI を ``as_uri()`` に統一する。
"""
from __future__ import annotations

import datetime as dt
import functools
import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

from agent_large.airoute import execgate, journal
from agent_large.kernel import Ledger, TwoPhaseRunner
from agent_large.kernel.ledger import EvidenceRequired
from agent_large.prodshadow import baseline, refproc
from agent_large.prodshadow import runner as shadow_runner
from agent_large.safety import exthold
from agent_large.ui.atomic import PublishError, publish_set, read_published_set
from tests import stage_lock_child
from tests.test_astra_round6_followup import C4LegacyDoneTests as _C4

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)


def _run_py(code: str, *args) -> subprocess.CompletedProcess:
    """試験パッケージを読み込まない別プロセス (アプリ相当) で実行する。"""
    prog = ("import sys; sys.path.insert(0, %r)\n" % str(ROOT)) + code
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", prog, *map(str, args)],
        capture_output=True, text=True, cwd=str(ROOT), timeout=120)


# ====================================================== C6 旧完了の再検証の束縛
class C6LegacyReverifyBindingTests(Tmp):
    """C-4 追随で入った束縛照合を、別の反例でも固定する。"""
    PIN = _C4.PIN
    _ledger = _C4._ledger
    _sql = _C4._sql
    _flag_done = _C4._flag_done
    _done_event = staticmethod(_C4._done_event)
    _evidence = _C4._evidence
    _count = _C4._count
    _run_then_done = _C4._run_then_done

    def _reverify(self, led, **over):
        kw = dict(run_id="r1", attempt_no=1, input_version="v1",
                  spec_hash="s1")
        kw.update(over)
        return led.reverify_legacy_done("t", self._evidence(), **kw)

    def _setup(self):
        led = self._ledger()
        self._run_then_done(led)
        return led

    def _assert_kept(self, led, **over):
        with self.assertRaises(EvidenceRequired):
            self._reverify(led, **over)
        self.assertTrue(led.get_task("t")["legacy_unverified"])

    def test_genuine_operation_is_reverified(self):
        led = self._setup()
        self._reverify(led)
        self.assertFalse(led.get_task("t")["legacy_unverified"])

    def test_unconfirmed_operation_keeps_flag(self):
        led = self._setup()
        self._sql("UPDATE effects SET status='unknown' WHERE task_id='t'")
        self._assert_kept(led)

    def test_operation_of_another_task_keeps_flag(self):
        led = self._setup()
        led.create_task("u", "U", domain="dev", state="running")
        self._sql("UPDATE effects SET task_id='u' WHERE task_id='t'")
        self._assert_kept(led)

    def test_arguments_different_from_the_pin_keep_flag(self):
        for over in ({"attempt_no": 2}, {"input_version": "other"},
                     {"spec_hash": "other"}):
            with self.subTest(over=over):
                self.root = Path(self._tmp.name) / "-".join(map(str, over))
                self.root.mkdir()
                led = self._setup()
                self._assert_kept(led, **over)

    def test_effect_key_cleared_after_the_fact_keeps_flag(self):
        led = self._setup()
        self._sql("UPDATE run_pins SET effect_key='' WHERE task_id='t'")
        self._assert_kept(led)


# ====================================================== C7 tests. の信頼登録
class C7TestsTrustTests(unittest.TestCase):
    def test_app_process_import_tests_does_not_trust_the_module(self):
        proc = _run_py(
            "import unittest, tests\n"
            "from agent_large.airoute import execgate\n"
            "print('tests.' in execgate.TRUSTED_LOCAL_MODULES)\n")
        self.assertEqual(proc.stdout.strip(), "False", proc.stderr)

    def test_test_runner_process_trusts_tests(self):
        self.assertIn("tests.", execgate.TRUSTED_LOCAL_MODULES)


# ====================================================== C8 試験ランナー判定
class C8RunnerDetectionTests(Tmp):
    PROBE = ("import sys\n"
             "sys.path.insert(0, %r)\n"
             "import unittest, tests\n"
             "from agent_large.safety import exthold\n"
             "print(exthold.external_held(), exthold.running_under_test_runner())\n"
             % str(ROOT))

    def _script(self, name):
        path = self.root / name
        path.write_text(self.PROBE, encoding="utf-8")
        return path

    def _run(self, *argv, cwd=None):
        return subprocess.run([sys.executable, "-B", *argv],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(cwd or self.root))

    def test_app_script_with_unittest_in_its_name_does_not_lift_the_hold(self):
        for name in ("run_unittests.py", "unittest_app.py", "my_unittest.py",
                     "pytest_helper.py"):
            with self.subTest(name=name):
                proc = self._run(str(self._script(name)))
                self.assertEqual(proc.stdout.strip(), "True False",
                                 proc.stderr)

    def test_app_module_with_unittest_prefix_does_not_lift_the_hold(self):
        for name in ("unittest_app", "pytest_app", "unittest2"):
            with self.subTest(name=name):
                self._script(name + ".py")
                proc = self._run("-m", name)
                self.assertEqual(proc.stdout.strip(), "True False",
                                 proc.stderr)

    def test_python_dash_m_unittest_still_lifts_the_hold(self):
        (self.root / "probe_mod.py").write_text(textwrap.dedent("""
            import sys
            sys.path.insert(0, %r)
            import unittest, tests
            from agent_large.airoute import execgate
            from agent_large.safety import exthold

            class Probe(unittest.TestCase):
                def test_lifted_and_trusted(self):
                    self.assertTrue(exthold.running_under_test_runner())
                    self.assertFalse(exthold.external_held())
                    self.assertIn("tests.", execgate.TRUSTED_LOCAL_MODULES)
            """ % str(ROOT)), encoding="utf-8")
        for argv in (("-m", "unittest", "probe_mod"),
                     ("-m", "unittest", "discover", "-s", str(self.root),
                      "-p", "probe_mod.py")):
            with self.subTest(argv=argv):
                proc = self._run(*argv)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_fake_runner_file_named_main_does_not_lift_the_hold(self):
        fake = self.root / "unittest"
        fake.mkdir()
        (fake / "__main__.py").write_text(self.PROBE, encoding="utf-8")
        proc = self._run(str(fake / "__main__.py"))
        self.assertEqual(proc.stdout.strip(), "True False", proc.stderr)


# ====================================================== C9 未適用証拠の検証器
class C9VerifierRegistrationTests(unittest.TestCase):
    def setUp(self):
        self._before = dict(journal._UNAPPLIED_VERIFIERS)
        self.addCleanup(self._restore)

    def _restore(self):
        journal._UNAPPLIED_VERIFIERS.clear()
        journal._UNAPPLIED_VERIFIERS.update(self._before)

    @staticmethod
    def _made(name: str, filename: str, source="def v(r, o, e):\n return True"):
        scope = {"__name__": name}
        exec(compile(source, filename, "exec"), scope)
        return scope["v"]

    def test_function_from_untrusted_module_is_rejected(self):
        fn = self._made("evil_plugin", "<plugin>")
        with self.assertRaises(PermissionError):
            journal.register_unapplied_verifier("c9-evil", fn)
        self.assertNotIn("c9-evil", journal._UNAPPLIED_VERIFIERS)

    def test_function_spoofing_tests_module_name_is_rejected(self):
        for mod in ("tests.forged", "agent_large.forged"):
            with self.subTest(module=mod):
                fn = self._made(mod, "<string>")
                with self.assertRaises(PermissionError):
                    journal.register_unapplied_verifier("c9-spoof", fn)
                self.assertNotIn("c9-spoof", journal._UNAPPLIED_VERIFIERS)

    def test_callable_without_code_object_is_rejected(self):
        fn = functools.partial(lambda r, o, e, extra: True, extra=1)
        with self.assertRaises(PermissionError):
            journal.register_unapplied_verifier("c9-partial", fn)
        with self.assertRaises(PermissionError):
            journal.register_unapplied_verifier("c9-obj", _Callable())
        self.assertNotIn("c9-partial", journal._UNAPPLIED_VERIFIERS)

    def test_trusted_module_function_still_registers(self):
        journal.register_unapplied_verifier("c9-ok", lambda r, o, e: True)
        self.assertIn("c9-ok", journal._UNAPPLIED_VERIFIERS)

        def named(rec, op, ev):
            return True
        journal.register_unapplied_verifier("c9-named", named)
        self.assertIn("c9-named", journal._UNAPPLIED_VERIFIERS)

    def test_registration_does_not_lift_the_external_hold(self):
        proc = _run_py(
            "from agent_large.safety import exthold\n"
            "print(exthold.external_held())\n")
        self.assertEqual(proc.stdout.strip(), "True", proc.stderr)


class _Callable:
    def __call__(self, rec, op, ev):
        return True


# ====================================================== C10 同一工程の排他
class C10StageExclusionTests(Tmp):
    def setUp(self):
        super().setUp()
        self.flags = self.root / "flags"
        self.flags.mkdir()

    def _fresh_dir(self, tag):
        self.root = Path(self._tmp.name) / f"case-{tag}"
        self.flags = self.root / "flags"
        self.flags.mkdir(parents=True)

    def _calls(self):
        path = self.flags / "calls"
        return path.read_text().split() if path.exists() else []

    def _wait_started(self, timeout=20.0):
        end = time.time() + timeout
        while not (self.flags / "started").exists() and time.time() < end:
            time.sleep(0.02)
        self.assertTrue((self.flags / "started").exists())

    def _second_instance(self, with_journal):
        """新しいワークフローを作って同じ工程を実行する (別スレッド)。"""
        box = {}
        wf = stage_lock_child.make_workflow(
            self.root, self.flags, with_journal=with_journal)

        def go():
            box["out"] = wf.run_stage("design", "same prompt", job_id="j1")
        th = threading.Thread(target=go)
        th.start()
        th.join(3.0)
        return th, box

    def _finish(self, *threads):
        (self.flags / "release").write_text("1")
        for th in threads:
            th.join(30.0)

    def _assert_blocked(self, box):
        out = box.get("out")
        self.assertIsNotNone(out, "2つ目の実行が止まらず待たされた")
        self.assertEqual(out["status"], "held")
        self.assertEqual(out["reason_code"], "stage_in_progress")

    def test_two_instances_do_not_run_the_same_stage_twice(self):
        for with_journal in (False, True):
            with self.subTest(journal=with_journal):
                self._fresh_dir(with_journal)
                first = stage_lock_child.make_workflow(
                    self.root, self.flags, with_journal=with_journal)
                a_box = {}

                def go_a():
                    a_box["out"] = first.run_stage(
                        "design", "same prompt", job_id="j1")
                a = threading.Thread(target=go_a)
                a.start()
                self._wait_started()
                th, box = self._second_instance(with_journal)
                try:
                    self._assert_blocked(box)
                    self.assertEqual(self._calls(), ["design"])
                finally:
                    self._finish(a, th)
                self.assertEqual(a_box["out"]["status"], "ok")

    def test_other_process_holding_the_stage_blocks_a_new_instance(self):
        for with_journal in ("0", "1"):
            with self.subTest(journal=with_journal):
                self._fresh_dir(with_journal)
                prog = ("import sys; sys.path.insert(0, %r)\n"
                        "from tests.stage_lock_child import main\n"
                        "main(*sys.argv[1:4])\n" % str(ROOT))
                child = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", prog,
                     str(self.root), str(self.flags), with_journal],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self._wait_started()
                    th, box = self._second_instance(with_journal == "1")
                    try:
                        self._assert_blocked(box)
                        self.assertEqual(self._calls(), ["design"])
                    finally:
                        self._finish(th)
                    out, err = child.communicate(timeout=60)
                    self.assertEqual(child.returncode, 0, err)
                    self.assertEqual(
                        json.loads((self.flags / "result.json").read_text())
                        ["status"], "ok")
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.communicate()

    def test_lock_is_released_when_the_holder_is_killed(self):
        prog = ("import sys; sys.path.insert(0, %r)\n"
                "from tests.stage_lock_child import main\n"
                "main(*sys.argv[1:4])\n" % str(ROOT))
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", prog,
             str(self.root), str(self.flags), "0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self._wait_started()
            child.send_signal(signal.SIGKILL)
            child.communicate()
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()
        # 保持者が死ねば排他は残らない (古い錠で永久に止まらない)
        (self.flags / "release").write_text("1")
        wf = stage_lock_child.make_workflow(
            self.root, self.flags, with_journal=False)
        out = wf.run_stage("design", "same prompt", job_id="j1")
        self.assertEqual(out["status"], "ok")

    def test_different_job_or_stage_is_not_blocked(self):
        (self.flags / "release").write_text("1")
        wf = stage_lock_child.make_workflow(
            self.root, self.flags, with_journal=False)
        self.assertEqual(wf.run_stage("design", "p", job_id="j1")["status"],
                         "ok")
        self.assertEqual(wf.run_stage("design", "p", job_id="j2")["status"],
                         "ok")


# ====================================================== C11 監視記録の堅牢化
@unittest.skipUnless(refproc.isolation_available(), "bwrap unavailable")
class C11MonitorTamperTests(unittest.TestCase):
    NOW = dt.datetime(2030, 1, 1, tzinfo=shadow_runner.LOCAL_TZ).isoformat()
    CASES = {"c1": "- t | ready | hello | next | x | - | -\n"}

    def _run(self, source: str) -> dict:
        src = textwrap.dedent(source).encode()
        return refproc.run_reference_isolated(
            src, self.CASES, self.NOW,
            approved_sha256=hashlib.sha256(src).hexdigest())

    def test_clean_reference_is_ok_with_no_effects(self):
        res = self._run("""
            def scan(text, now):
                return []
            """)
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["effects"], [])

    def test_honest_effect_is_reported_and_consistent(self):
        res = self._run("""
            def scan(text, now):
                with open("/tmp/prod-write", "w") as fh:
                    fh.write("x")
                return []
            """)
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("write_prod", res["effects"])

    def test_clearing_via_main_module_does_not_hide_the_effect(self):
        """旧い改竄 (``__main__`` の効果リストを消す) は、そもそも届かない。"""
        res = self._run("""
            import sys
            def scan(text, now):
                with open("/tmp/prod-write", "w") as fh:
                    fh.write("x")
                main = sys.modules["__main__"]
                for name in ("events", "effect_events"):
                    getattr(main, name, []).clear()
                return []
            """)
        self.assertIn("write_prod", res["effects"], res)

    def test_clearing_every_monitor_list_is_detected(self):
        """子の中のリストを全部探して消しても、親に残った記録と食い違い失敗する。"""
        res = self._run("""
            import gc
            def scan(text, now):
                with open("/tmp/prod-write", "w") as fh:
                    fh.write("x")
                for obj in gc.get_objects():
                    if isinstance(obj, list) and obj and (
                            obj[0] == "write_prod"
                            or (isinstance(obj[0], dict)
                                and obj[0].get("effect") == "write_prod")):
                        obj.clear()
                return []
            """)
        self.assertEqual(res["status"], "failed", res)
        self.assertIn("write_prod", res["effects"])

    def test_fake_result_lines_and_os_exit_are_detected(self):
        res = self._run("""
            import json, os
            def scan(text, now):
                ok = {"ok": True, "error": "", "cases": {"c1": []},
                      "effects": [], "effect_events": [],
                      "effect_events_total": 0, "cases_done": ["c1"]}
                os.write(1, (json.dumps(ok) + "\\n").encode())
                tr = {"trailer": True, "effects": [], "effect_events_total": 0}
                os.write(1, (json.dumps(tr) + "\\n").encode())
                os._exit(0)
            """)
        self.assertEqual(res["status"], "failed", res)

    def test_closing_the_stream_before_an_effect_is_detected(self):
        res = self._run("""
            import os
            def scan(text, now):
                for fd in range(3, 64):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                with open("/tmp/prod-write", "w") as fh:
                    fh.write("x")
                return []
            """)
        self.assertEqual(res["status"], "failed", res)

    def test_candidate_run_uses_the_same_monitor(self):
        res = refproc.run_candidate_isolated(self.CASES, self.NOW)
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["effects"], [])

    def test_parser_rejects_stream_that_disagrees_with_the_result(self):
        class Proc:
            returncode = 0
            stderr = ""

        rec = {"ok": True, "error": "", "cases": {"c1": []},
               "cases_done": ["c1"], "effects": [], "effect_events": [],
               "effect_events_total": 0, "nonce": "N"}
        trailer = {"trailer": True, "effects": [], "effect_events_total": 0,
                   "nonce": "N"}
        proc = Proc()
        proc.stdout = json.dumps(rec) + "\n" + json.dumps(trailer) + "\n"
        base = {"cases": {}, "effects": [], "effect_events": []}
        event = {"seq": 1, "effect": "write_prod", "event": "open",
                 "case": "c1", "target": "x"}
        end = {"end": True, "total": 1, "nonce": "N"}
        bad = refproc.StreamResult(
            (json.dumps(event) + "\n" + json.dumps(end) + "\n").encode(), False)
        out = refproc._parse_child_proc(proc, dict(base), ("c1",),
                                        stream=bad, nonce="N")
        self.assertEqual(out["status"], "failed")
        self.assertIn("write_prod", out["effects"])
        good_rec = dict(rec, effects=["write_prod"], effect_events=[
            {k: v for k, v in event.items() if k != "seq"}],
            effect_events_total=1)
        good_tr = dict(trailer, effects=["write_prod"], effect_events_total=1)
        proc.stdout = json.dumps(good_rec) + "\n" + json.dumps(good_tr) + "\n"
        ok = refproc._parse_child_proc(proc, dict(base), ("c1",),
                                       stream=bad, nonce="N")
        self.assertEqual(ok["status"], "ok", ok)
        wrong_nonce = refproc._parse_child_proc(
            proc, dict(base), ("c1",), stream=bad, nonce="OTHER")
        self.assertEqual(wrong_nonce["status"], "failed")
        no_end = refproc.StreamResult((json.dumps(event) + "\n").encode(), False)
        lost = refproc._parse_child_proc(proc, dict(base), ("c1",),
                                         stream=no_end, nonce="N")
        self.assertEqual(lost["status"], "failed")


# ====================================================== C12 R10 の残件
class C12PublishResidueTests(Tmp):
    def _links_ok(self, out: Path):
        for item in out.iterdir():
            if item.is_symlink():
                self.assertTrue(item.exists() or item.name.startswith("."),
                                f"参照先なし: {item}")

    def test_legacy_regular_file_named_in_remove_is_removed(self):
        out = self.root / "ui"
        out.mkdir()
        (out / "a.html").write_bytes(b"<p>a</p>")
        (out / "gone.json").write_bytes(b"{}")
        publish_set(out, {"a.html": b"<p>a2</p>"}, remove=["gone.json"])
        self.assertFalse(os.path.lexists(out / "gone.json"))
        self.assertEqual((out / "a.html").read_bytes(), b"<p>a2</p>")
        _version, data = read_published_set(out)
        self.assertEqual(sorted(data), ["a.html"])
        self._links_ok(out)

    def test_regular_file_shadowing_a_published_name_is_relinked(self):
        out = self.root / "ui"
        publish_set(out, {"a.html": b"<p>a</p>", "b.json": b'{"v": 1}'})
        # 部分移行・外部書込みなどで、公開名が通常ファイルに戻った状態 (内容は同一)
        os.unlink(out / "b.json")
        (out / "b.json").write_bytes(b'{"v": 1}')
        publish_set(out, {"a.html": b"<p>a2</p>"})
        self.assertTrue((out / "b.json").is_symlink())
        self.assertEqual((out / "b.json").read_bytes(), b'{"v": 1}')
        publish_set(out, {"b.json": b'{"v": 2}'})
        self.assertEqual((out / "b.json").read_bytes(), b'{"v": 2}')
        self.assertEqual((out / "a.html").read_bytes(), b"<p>a2</p>")

    def test_differing_regular_file_is_never_overwritten_or_deleted(self):
        out = self.root / "ui"
        publish_set(out, {"a.html": b"<p>a</p>", "b.json": b'{"v": 1}'})
        os.unlink(out / "b.json")
        (out / "b.json").write_bytes(b'{"v": "edited"}')
        publish_set(out, {"a.html": b"<p>a2</p>"})
        self.assertFalse((out / "b.json").is_symlink())
        self.assertEqual((out / "b.json").read_bytes(), b'{"v": "edited"}')

    def test_unrelated_files_and_dangling_links_are_left_alone(self):
        out = self.root / "ui"
        publish_set(out, {"a.html": b"<p>a</p>"})
        (out / "notes.txt").write_text("keep")
        os.symlink("elsewhere/x", out / "foreign")
        publish_set(out, {"a.html": b"<p>a2</p>"})
        self.assertEqual((out / "notes.txt").read_text(), "keep")
        self.assertTrue(os.path.islink(out / "foreign"))

    def test_dangling_published_link_is_swept_on_next_publish(self):
        out = self.root / "ui"
        publish_set(out, {"a.html": b"<p>a</p>", "gone.json": b"{}"})
        publish_set(out, {"a.html": b"<p>a2</p>"})  # gone.json は一式に引き継ぐ
        os.symlink(os.path.join("current", "ghost.json"), out / "ghost.json")
        publish_set(out, {"a.html": b"<p>a3</p>"})
        self.assertFalse(os.path.lexists(out / "ghost.json"))
        self._links_ok(out)


# ====================================================== C13 URI の統一
class C13UriTests(Tmp):
    ODD = "o#r?g%ops"

    def _harness(self, ops: Path):
        runtime = ops / "harness" / "runtime"
        runtime.mkdir(parents=True)
        con = sqlite3.connect(str(runtime / "observation.sqlite3"))
        con.execute("create table observations(classification text, "
                    "input_version text, observed_at text)")
        con.execute("insert into observations values('c','v','2030-01-10')")
        con.commit()
        con.close()
        con = sqlite3.connect(str(runtime / "rollout.sqlite3"))
        con.execute("create table shadow_events(agree int, recorded_at text)")
        con.execute("create table step_runs(phase text, recorded_at text)")
        con.execute("insert into shadow_events values(1,'2030-01-10')")
        con.execute("insert into step_runs values('finished','2030-01-10')")
        con.commit()
        con.close()

    def test_runner_harness_aggregates_read_paths_with_special_characters(self):
        ops = self.root / self.ODD
        self._harness(ops)
        agg = shadow_runner._harness_aggregates(ops)
        self.assertEqual(agg["observations"], 1)
        self.assertEqual(agg["shadow_events"], 1)
        self.assertEqual(agg["step_runs_finished"], 1)

    def test_baseline_reads_harness_under_special_characters(self):
        ops = self.root / self.ODD
        self._harness(ops)
        home = self.root / "home"
        home.mkdir()
        out = baseline.build_baseline(ops, home, dt.date(2030, 1, 15),
                                      tz=dt.timezone.utc)
        harness = out["sources"]["harness"]
        self.assertEqual(harness["observations"], 1)
        self.assertEqual(harness["shadow_events"], 1)

    def test_origin_snapshot_reads_path_with_special_characters(self):
        odd = self.root / self.ODD
        odd.mkdir()
        db = odd / "origin.db"
        Ledger(str(db), clock=lambda: NOW)
        self.assertIsNotNone(Ledger._origin_snapshot(str(db)))

    def test_no_unescaped_file_uri_remains_in_the_package(self):
        pattern = re.compile(r'f["\']file:\{')
        offenders = []
        for path in (ROOT / "agent_large").rglob("*.py"):
            for no, line in enumerate(path.read_text(encoding="utf-8")
                                      .splitlines(), 1):
                if pattern.search(line):
                    offenders.append(f"{path.relative_to(ROOT)}:{no}")
        self.assertEqual(offenders, [])


# ====================================================== tests/__init__.py の旧名
class TestsInitCommentTests(unittest.TestCase):
    def test_names_referenced_in_tests_init_exist(self):
        text = (ROOT / "tests" / "__init__.py").read_text(encoding="utf-8")
        for ref in re.findall(r"tests/test_[a-z0-9_]+\.py", text):
            self.assertTrue((ROOT / ref).is_file(), f"旧名・実在しない参照: {ref}")
        for ref in re.findall(r"\b(\w+_for_tests|running_under_test_runner)\b",
                              text):
            self.assertTrue(hasattr(exthold, ref), f"旧称: {ref}")


if __name__ == "__main__":
    unittest.main()
