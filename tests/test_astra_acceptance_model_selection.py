"""Astra 受入 01 / 02 / 16 とモデル選択の残課題の試験。架空データのみ。

01 セットアップを含む全経路で、許可なしのAI探索・通信が0回であること
02 Muse の3工程を、再起動 (別プロセス) をまたいで順番に完了できること
16 探索・通常出力・公開抽出が、選択した系統に限られること
"""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_large.airoute import MUSE_TARGET, ProfileStore, discovery
from agent_large.local_loop import doctor
from agent_large.publish import PublishConfig, build_public_package

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "model_setup.py"
_spec = importlib.util.spec_from_file_location("model_setup_acc", SCRIPT)
model_setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(model_setup)

NOW = 1_700_000_000.0
KNOWN_NAMES = {name for cli in discovery.KNOWN_CLIS.values()
               for name in cli.executables}


def two_family_draft():
    return {
        "schema_version": 1, "revision": 0, "preference": "balanced",
        "connections": {"chatgpt": {"adapter": "unregistered",
                                    "billing": None, "label": "A"},
                        "claude": {"adapter": "unregistered",
                                   "billing": None, "label": "B"}},
        "candidates": {}, "roles": {},
    }


def one_family_draft():
    return {
        "schema_version": 1, "revision": 0, "preference": "balanced",
        "connections": {"chatgpt": {"adapter": "unregistered",
                                    "billing": None, "label": "A"}},
        "candidates": {}, "roles": {},
    }


def muse_only_profile():
    return {
        "schema_version": 1, "revision": 0, "muse_only": True,
        "connections": {}, "candidates": {},
        "roles": {role: {"mode": "manual", "target": MUSE_TARGET,
                         "effort": None, "on_unavailable": "ask"}
                  for role in ("design", "implementation", "review")},
    }


class Monitor:
    """探索関数・外部プロセス起動・通信の呼出しを全部数える。"""

    def __init__(self):
        self.which, self.probes, self.detects = [], [], []
        self.subprocess_known, self.network = [], []
        self._stack = None

    def __enter__(self):
        real_which = shutil.which
        real_probe = discovery.probe_known_cli
        real_detect = discovery.detect_clis
        real_run, real_popen = subprocess.run, subprocess.Popen
        mon = self

        def which(name, *a, **k):
            mon.which.append(str(name))
            return real_which(name, *a, **k)

        def probe(known, **k):
            mon.probes.append(known.adapter_id)
            return real_probe(known, **k)

        def detect(*a, **k):
            mon.detects.append(1)
            return real_detect(*a, **k)

        def note_cmd(args):
            first = args[0] if isinstance(args, (list, tuple)) and args else args
            if isinstance(first, (str, os.PathLike)) \
                    and Path(str(first).split()[0]).name in KNOWN_NAMES:
                mon.subprocess_known.append(Path(str(first)).name)

        def run(args, *a, **k):
            note_cmd(args)
            return real_run(args, *a, **k)

        class Popen(real_popen):
            def __init__(self, args, *a, **k):
                note_cmd(args)
                super().__init__(args, *a, **k)

        def connect(self_sock, address, *a, **k):
            mon.network.append(str(address))
            raise OSError("network blocked by test monitor")

        from contextlib import ExitStack
        self._stack = ExitStack()
        for target, attr, repl in (
                (shutil, "which", which),
                (discovery, "probe_known_cli", probe),
                (discovery, "detect_clis", detect),
                (subprocess, "run", run),
                (subprocess, "Popen", Popen),
                (socket.socket, "connect", connect)):
            self._stack.enter_context(mock.patch.object(target, attr, repl))
        return self

    def __exit__(self, *exc):
        self._stack.close()
        return False

    def probed_known_names(self):
        return [n for n in self.which if n in KNOWN_NAMES]


class DiscoveryMonitorTest(unittest.TestCase):
    """受入01: 許可なしの全経路でAI探索・通信が0回。"""

    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self._bin = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.addCleanup(self._bin.cleanup)
        self.root = Path(self._root.name)
        self.bindir = Path(self._bin.name)
        self.marker = self.bindir / "executed.marker"
        for name in KNOWN_NAMES:  # 見つかる状態にしておく (探索すれば見つかる)
            path = self.bindir / name
            path.write_text(f"#!/bin/sh\ntouch {self.marker}\n", encoding="utf-8")
            path.chmod(0o755)

    def op(self, operation, payload=None, **kw):
        kw.setdefault("root", str(self.root))
        kw.setdefault("now", NOW)
        kw.setdefault("path_env", str(self.bindir))
        return model_setup.run_operation(operation, payload or {}, **kw)

    def _setup_script_in_temp_root(self):
        spec = importlib.util.spec_from_file_location(
            "setup_muse_acc", ROOT / "scripts" / "setup_muse.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        work = self.root / "work"
        (work / "config").mkdir(parents=True)
        shutil.copyfile(ROOT / "config" / "domains.example.json",
                        work / "config" / "domains.example.json")
        mod.ROOT = work
        return mod

    def test_all_paths_without_consent_probe_and_connect_nothing(self):
        ProfileStore(self.root, "default").save_draft(
            two_family_draft(), expected_revision=0)
        with Monitor() as mon:
            setup = self._setup_script_in_temp_root()
            self.assertEqual(setup.main(["--skip-tests"]), 0)
            doctor(self.root, probe=False)
            for operation, payload in (
                    ("show", {}), ("preview", {}), ("recommend", {}),
                    ("plan", {}), ("prepare", {}), ("verify", {}),
                    ("run-stage", {"role": "design", "prompt": "x", "job_id": "j"}),
                    ("resume", {}), ("export", {}), ("consent", {}),
                    ("detect", {})):
                self.op(operation, payload)
            self.op("apply", {"profile": muse_only_profile(),
                              "expected_revision": 0})
            for operation, payload in (
                    ("show", {}), ("plan", {}), ("verify", {}),
                    ("run-stage", {"role": "review", "prompt": "x", "job_id": "j2"}),
                    ("export", {}), ("detect", {})):
                self.op(operation, payload)
        self.assertEqual(mon.probed_known_names(), [])
        self.assertEqual(mon.probes, [])
        self.assertEqual(mon.detects, [])      # 許可なしでは探索関数すら呼ばない
        self.assertEqual(mon.subprocess_known, [])
        self.assertEqual(mon.network, [])
        self.assertFalse(self.marker.exists())

    def test_monitor_would_notice_a_probe(self):
        """陰性対照: 許可つきの探索はモニターに映る (監視が空振りでないことの確認)。"""
        ProfileStore(self.root, "default").save_draft(
            one_family_draft(), expected_revision=0)
        with Monitor() as mon:
            result, code = self.op("detect", {}, host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0, result)
        self.assertEqual(mon.probed_known_names(), ["codex"])
        self.assertEqual(mon.probes, ["codex"])
        self.assertEqual(mon.network, [])
        self.assertFalse(self.marker.exists())  # 見つけても起動しない

    def test_stdin_self_declared_consent_never_probes(self):
        ProfileStore(self.root, "default").save_draft(
            one_family_draft(), expected_revision=0)
        with Monitor() as mon:
            self.op("detect", {"host_consent": ["local_probe:chatgpt"],
                               "consent": {"local_probe": True}})
        self.assertEqual(mon.probed_known_names(), [])


class SelectedOnlyTest(unittest.TestCase):
    """受入16: 探索・通常出力・保存・公開抽出が選択した系統に限られる。"""

    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self._bin = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.addCleanup(self._bin.cleanup)
        self.root = Path(self._root.name)
        self.bindir = Path(self._bin.name)
        for name in KNOWN_NAMES:
            path = self.bindir / name
            path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            path.chmod(0o755)
        self.store = ProfileStore(self.root, "default")
        self.store.save_draft(one_family_draft(), expected_revision=0)

    def op(self, operation, payload=None, **kw):
        return model_setup.run_operation(
            operation, payload or {}, root=str(self.root), now=NOW,
            path_env=str(self.bindir), **kw)

    def test_normal_output_and_saved_state_contain_only_selected_family(self):
        with Monitor() as mon:
            result, code = self.op("detect", {},
                                   host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0, result)
        self.assertEqual(mon.probed_known_names(), ["codex"])
        entries = result["detection"]["entries"]
        # 下書きの接続 (adapter=unregistered) 自身は「未対応」として載る。
        # 選んでいない系統の既知CLI (claude/gemini/agy) は載らない。
        self.assertIn("codex", entries)
        self.assertLessEqual(set(entries), {"codex", "unregistered"})
        # 検出結果の出力 (detection) に限る。choices は初回の選択肢メニューで、
        # 系統名が並ぶのは仕様 (探索結果ではない)。
        text = json.dumps(result["detection"], ensure_ascii=False)
        for other in ("claude", "gemini", "agy"):
            self.assertNotIn(f'"{other}"', text, other)
        self.assertNotIn("not_selected", text)
        saved = (self.store.dir / "discovery.local.json").read_text("utf-8")
        for other in ("claude", "gemini", "agy"):
            self.assertNotIn(f'"{other}"', saved, other)
        self.assertNotIn(str(self.bindir), json.dumps(result))  # フルパスは出さない
        shown, _ = self.op("show", {})
        shown_text = json.dumps(shown["detection"], ensure_ascii=False)
        for other in ("claude", "gemini", "agy"):
            self.assertNotIn(f'"{other}"', shown_text, other)

    def test_public_extraction_has_no_discovery_or_state_files(self):
        self.op("detect", {}, host_consent=["local_probe:chatgpt"])
        state_dir = self.store.dir
        self.assertTrue((state_dir / "discovery.local.json").is_file())
        with tempfile.TemporaryDirectory() as out:
            dist = Path(out) / "dist"
            # 実際に作られた状態ファイルを含む配布元から、パッケージを作る
            src = self.root
            (src / "README.md").write_text("# demo\n", encoding="utf-8")
            result = build_public_package(src, dist, PublishConfig(),
                                          license_name="MIT")
            kept = {f["path"] for f in result.files} if hasattr(result, "files") \
                else {str(p.relative_to(dist)) for p in dist.rglob("*") if p.is_file()}
            self.assertFalse(any(p.startswith("private/") for p in kept), kept)
            for path in dist.rglob("*"):
                if path.is_file():
                    text = path.read_text(encoding="utf-8", errors="replace")
                    self.assertNotIn(str(self.bindir), text, path.name)
                    self.assertNotIn("local_probe", text, path.name)
                    self.assertNotIn("discovery.local", path.name)


class MuseThreeStageRestartTest(unittest.TestCase):
    """受入02: Muse の3工程を、毎回別プロセス (=再起動) で順番に完了できる。"""

    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.root = self._root.name

    def cli(self, operation, payload):
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), operation, "--json",
             "--root", self.root, "--scope", "default"],
            input=json.dumps(payload), text=True, capture_output=True, cwd=ROOT)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, (proc.stdout, proc.stderr))
        return proc.returncode, json.loads(lines[0])

    def _issue(self, role, job="job-1"):
        code, out = self.cli("run-stage", {"role": role, "prompt": "依頼",
                                           "job_id": job})
        return code, out

    def test_three_stages_complete_in_order_across_restarts(self):
        code, out = self.cli("apply", {"profile": muse_only_profile(),
                                       "expected_revision": 0})
        self.assertEqual(code, 0, out)
        code, d = self._issue("design")
        self.assertEqual((code, d["reason_code"]), (3, "pending_host"))
        rid_design = d["handoff"]["request_id"]

        # 設計が未完了のうちは、実装も審査も始めない (再起動後も)
        for later in ("implementation", "review"):
            code, out = self._issue(later)
            self.assertEqual((code, out["reason_code"]),
                             (3, "earlier_stage_pending"), later)

        # 設計の結果を受け取る
        code, out = self.cli("resume", {"request_id": rid_design,
                                        "answer": "設計案", "job_id": "job-1"})
        self.assertEqual((code, out["status"]), (0, "ok"))
        # 二重受領は再起動後も拒否
        code, out = self.cli("resume", {"request_id": rid_design,
                                        "answer": "設計案", "job_id": "job-1"})
        self.assertEqual((code, out["reason_code"]), (3, "duplicate_result"))

        # 実装: 審査はまだ始められない
        code, i = self._issue("implementation")
        self.assertEqual((code, i["reason_code"]), (3, "pending_host"))
        rid_impl = i["handoff"]["request_id"]
        code, out = self._issue("review")
        self.assertEqual((code, out["reason_code"]), (3, "earlier_stage_pending"))
        # 設計の依頼IDで実装を完了させることはできない
        code, out = self.cli("resume", {"request_id": rid_design,
                                        "answer": "x", "job_id": "job-1",
                                        "stage_id": "implementation"})
        self.assertNotEqual(code, 0)
        code, out = self.cli("resume", {"request_id": rid_impl,
                                        "answer": "実装", "job_id": "job-2"})
        self.assertEqual((code, out["reason_code"]), (3, "request_mismatch"))
        code, out = self.cli("resume", {"request_id": rid_impl,
                                        "answer": "実装", "job_id": "job-1"})
        self.assertEqual((code, out["status"]), (0, "ok"))

        # 審査
        code, r = self._issue("review")
        self.assertEqual((code, r["reason_code"]), (3, "pending_host"))
        code, out = self.cli("resume", {"request_id": r["handoff"]["request_id"],
                                        "answer": "審査結果", "job_id": "job-1"})
        self.assertEqual((code, out["status"]), (0, "ok"))

        # 状態: 3件とも完了、未完了の保留なし、本文は保存されていない
        store = ProfileStore(Path(self.root), "default")
        requests = store.load_pending()["requests"]
        self.assertEqual({r["role"]: r["state"] for r in requests.values()},
                         {"design": "completed", "implementation": "completed",
                          "review": "completed"})
        text = store.pending_path.read_text(encoding="utf-8")
        for body in ("設計案", "実装", "審査結果", "依頼"):
            self.assertNotIn(f'"{body}"', text)

    def test_other_job_is_not_blocked_by_pending_stage(self):
        self.cli("apply", {"profile": muse_only_profile(), "expected_revision": 0})
        self._issue("design", job="job-a")
        # 別ジョブの前工程 (設計) は、job-a の保留に邪魔されず発行できる
        code, out = self._issue("design", job="job-b")
        self.assertEqual((code, out["reason_code"]), (3, "pending_host"))
        # 設計の完了証拠が無いジョブの実装は始めない (P0-05: 安全側の期待値更新)
        code, out = self._issue("implementation", job="job-c")
        self.assertEqual((code, out["reason_code"]),
                         (3, "earlier_stage_incomplete"))

    def test_expired_earlier_request_holds_later_stage_until_redone(self):
        """P0-05: 期限切れ・未記録の前工程は、完了証拠がないので後工程を始めさせない。
        ただし永久に詰まらない: 前工程を発行し直して完了すれば後工程へ進める。"""
        self.cli("apply", {"profile": muse_only_profile(), "expected_revision": 0})
        _, d = self._issue("design")
        store = ProfileStore(Path(self.root), "default")
        data = store.load_pending()
        for rec in data["requests"].values():
            rec["expires_at"] = 1.0   # 期限切れにする
        store.save_pending(data)
        code, out = self._issue("implementation")
        self.assertEqual((code, out["reason_code"]),
                         (3, "earlier_stage_incomplete"))
        self.assertNotIn("handoff", out)  # 後工程の依頼は発行されない
        # 前工程の発行し直し → 受領 → 後工程の開始
        code, d2 = self._issue("design")
        self.assertEqual((code, d2["reason_code"]), (3, "pending_host"))
        self.assertNotEqual(d2["handoff"]["request_id"],
                            d["handoff"]["request_id"])
        code, out = self.cli("resume", {"request_id": d2["handoff"]["request_id"],
                                        "answer": "設計案", "job_id": "job-1"})
        self.assertEqual((code, out["status"]), (0, "ok"))
        code, out = self._issue("implementation")
        self.assertEqual((code, out["reason_code"]), (3, "pending_host"))


from tests import test_model_discovery as _tmd  # noqa: E402  (基底クラスだけ使う)


class ExecutableGoneTest(_tmd.DiscoveryTestBase):
    """CLI-T11〜T15: 検出後に実行ファイルが消えた場合は、起動も送信もしない。"""

    def _prepare(self):
        probe_calls = []
        registry = _tmd.AdapterRegistry()

        def status_probe(realpath, connection_id, profile):
            probe_calls.append(realpath)
            return {"status": "ready"}

        registry.register(
            "codex", lambda spec, prompt: _tmd.ExecutorResult(
                status="ok", answer="外部の成果", sent=True),
            family="chatgpt", executables=("codex",), status_probe=status_probe)
        self.fake.install("codex")
        self.save_draft()
        _, code = self.op("detect", {}, registry=registry,
                          host_consent=["local_probe:chatgpt"])
        self.assertEqual(code, 0)
        self.apply(_tmd.codex_profile())
        self.op("consent", {}, host_consent=["auth_check:codex", "send:codex"])
        return registry, probe_calls

    def test_deleted_binary_is_binary_changed_and_never_launched(self):
        registry, probe_calls = self._prepare()
        (self.bindir / "codex").unlink()
        result, code = self.op("verify", {"connection_id": "codex"},
                               registry=registry)
        self.assertEqual((code, result["reason_code"]), (3, "binary_changed"))
        self.assertEqual(probe_calls, [])
        self.assertFalse(self.fake.marker.exists())
        result, _ = self.op("consent", {})
        self.assertEqual(result["grants"], [])  # 許可は失効する

    def test_deleted_binary_blocks_send_and_falls_back_to_hold(self):
        registry, probe_calls = self._prepare()
        (self.bindir / "codex").unlink()
        result, code = self.op(
            "run-stage", {"role": "design", "prompt": "x", "job_id": "j"},
            registry=registry)
        self.assertNotEqual(code, 0)
        self.assertNotEqual(result.get("status"), "ok")
        self.assertEqual(probe_calls, [])
        self.assertFalse(self.fake.marker.exists())


if __name__ == "__main__":
    unittest.main()
