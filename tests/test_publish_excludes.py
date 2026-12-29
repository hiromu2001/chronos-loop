"""P0-3 混入防止: .gitignore と クリーン抽出の除外条件の一致、キャッシュ不在。"""
import sys
import tempfile
import unittest
from pathlib import Path

from agent_large.publish import extract_clean
from agent_large.publish.excludes import (EXCLUDED_DIR_NAMES, gitignore_entries,
                                          render_gitignore, render_gitignore_lines)

ROOT = Path(__file__).resolve().parent.parent

# 実行時に出来る生成物・個人設定の代表例: 抽出では必ず除外される
EXCLUDED_SAMPLES = [
    "config/domains.local.json", "settings.local.yaml", "overlay.private/a.txt",
    "private/note.txt", "overlay/x.txt", "app.private.json", ".env", ".env.production",
    "run.log", "logs/a.txt", "state/leases.json", "runtime/x.txt",
    "approval-tokens.json", "ledger.db", "events.jsonl", "episodic.jsonl",
    "dashboard.html", "dashboard.json", "dashboard/index.txt", "latest.json",
    "baseline-14d.json", "metrics-out/result.txt", "transcripts/t.txt",
    "pkg/__pycache__/m.cpython-312.pyc", "m.pyc", ".writer.lock",
]
KEPT_SAMPLES = ["README.md", "config/domains.example.json", "pkg/mod.py",
                "tests/test_a.py", "examples/queue.example.json"]


class TestGitignoreMatchesExtractor(unittest.TestCase):
    def test_gitignore_file_is_generated_from_the_same_list(self):
        text = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertEqual(gitignore_entries(text), render_gitignore_lines())
        self.assertEqual(text, render_gitignore())

    def test_gitignore_covers_required_categories(self):
        entries = set(gitignore_entries((ROOT / ".gitignore").read_text(encoding="utf-8")))
        for required in ("config/*.local.json", "overlay.private/", "__pycache__/",
                         "*.log", "*.jsonl", "approval-tokens.json", "dashboard.html",
                         "state/", "logs/", "metrics-out/", ".env"):
            self.assertIn(required, entries)

    def test_extractor_excludes_every_sample_and_keeps_normal_files(self):
        with tempfile.TemporaryDirectory() as src_dir, tempfile.TemporaryDirectory() as out:
            src = Path(src_dir)
            for rel in EXCLUDED_SAMPLES + KEPT_SAMPLES:
                path = src / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("placeholder\n", encoding="utf-8")
            result = extract_clean(src, Path(out) / "clean")
            kept = {f["path"] for f in result.files}
            for rel in KEPT_SAMPLES:
                self.assertIn(rel, kept)
            for rel in EXCLUDED_SAMPLES:
                top = rel.split("/")[0]
                self.assertTrue(rel in result.excluded or top in result.excluded
                                or any(rel.startswith(e + "/") for e in result.excluded),
                                rel)
                self.assertNotIn(rel, kept)

    def test_dir_names_in_gitignore_are_excluded_dirs(self):
        entries = set(gitignore_entries((ROOT / ".gitignore").read_text(encoding="utf-8")))
        for name in EXCLUDED_DIR_NAMES:
            self.assertIn(name + "/", entries)


class TestNoBytecodeInCandidate(unittest.TestCase):
    def test_no_pycache_or_pyc_in_tree(self):
        # テスト実行そのもので作られた分は PYTHONDONTWRITEBYTECODE=1 で作らない運用。
        if not sys.dont_write_bytecode:
            self.skipTest("バイトコード書込み有効の実行では検査しない(-B / PYTHONDONTWRITEBYTECODE=1 で実行)")
        stray = [p for p in ROOT.rglob("*.pyc")] + [p for p in ROOT.rglob("__pycache__")]
        self.assertEqual(stray, [], "候補ツリーにバイトコードが残っている")


if __name__ == "__main__":
    unittest.main()
