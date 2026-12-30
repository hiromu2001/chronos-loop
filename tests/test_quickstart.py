"""P1-2 クイックスタート: 実データなしで実際に動くことを確認する。"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_large.safety import exthold
from agent_large.ui.live import parse_work_queue

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"


def load_quickstart():
    spec = importlib.util.spec_from_file_location("quickstart_example", EXAMPLES / "quickstart.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestExampleInputs(unittest.TestCase):
    def test_json_examples_parse(self):
        for name in ("observations.example.json", "gate-requests.example.json"):
            with self.subTest(name=name):
                json.loads((EXAMPLES / name).read_text(encoding="utf-8"))

    def test_queue_example_parses_without_warnings(self):
        tasks, warnings = parse_work_queue(
            (EXAMPLES / "work-queue.example.md").read_text(encoding="utf-8"))
        self.assertEqual(warnings, [])
        self.assertEqual(len(tasks), 10)
        self.assertEqual({t.state for t in tasks} >= {"running", "blocked-gate", "done"}, True)

    def test_observations_cover_all_seven_domains(self):
        obs = json.loads((EXAMPLES / "observations.example.json").read_text(encoding="utf-8"))
        self.assertEqual({k for k in obs if not k.startswith("_")},
                         {"research", "study", "routine", "schedule", "dev", "hobby", "career"})


class TestQuickstartRuns(unittest.TestCase):
    def test_main_returns_zero_and_writes_outputs(self):
        quickstart = load_quickstart()
        # 公開入口と同じ保留状態 (外部実行の保留を解かない) で動かす
        with tempfile.TemporaryDirectory() as out, exthold.enforced_for_tests():
            rc = quickstart.main(["--out", out, "--quiet"])
            self.assertEqual(rc, 0)
            for name in ("dashboard.html", "dashboard.json", "digest-morning.md",
                         "digest-evening.md", "metrics/snapshots.jsonl"):
                self.assertTrue((Path(out) / name).is_file(), name)

    def test_shell_script_runs_from_another_directory(self):
        with tempfile.TemporaryDirectory() as out, tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(
                ["sh", str(EXAMPLES / "quickstart.sh"), "--out", out, "--quiet"],
                cwd=cwd, capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((Path(out) / "dashboard.json").is_file())

    def test_python_entry_prints_expected_summary(self):
        with tempfile.TemporaryDirectory() as out:
            proc = subprocess.run(
                [sys.executable, "-B", str(EXAMPLES / "quickstart.py"), "--out", out],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("結果: すべて期待どおり", proc.stdout)
            self.assertIn("[4/4]", proc.stdout)


if __name__ == "__main__":
    unittest.main()
