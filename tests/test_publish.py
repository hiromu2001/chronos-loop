"""PUB-01 公開基盤・個人情報隔離のテスト。

対象は架空ツリーのみ。実個人ファイルは読まない。偽の秘密情報は
断片から組み立て、このファイル自体に検出対象の字面を残さない。
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_large.contracts.types import GATE_ALLOW, GATE_DENY, GATE_HOLD
from agent_large.publish import (ExtractionRefused, PublishConfig,
                                 PublishRefused, TestSuiteResult,
                                 aggregate_test_results, build_public_package,
                                 extract_clean, publish, publish_gate,
                                 rollback_extraction, scan_text, scan_tree)
from agent_large.publish import scanner as scanner_mod

J = "".join
FAKE_AWS = J(["AK", "IA", "1234567890ABCDEF"])
FAKE_GH = J(["gh", "p_", "a1B2c3D4e5F6g7H8i9J0k1L2"])
FAKE_PW = J(["correct", "-horse-", "battery-99"])
FAKE_NAME = J(["Alice", "Exampleton"])          # 架空の固有名詞
FAKE_HOME = J(["/", "home", "/", "someuser", "/project/file.py"])
FAKE_EMAIL = J(["person", "@", "corp-site.example.jp"])
SENSITIVE = J(["subject", "_id"])
COMPETITION = J(["Restricted", " Data"])


def write(root: Path, rel: str, content: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


class ScanTextTest(unittest.TestCase):
    def categories(self, text, config=None):
        return [f.category for f in scan_text(text, config)]

    def test_clean_code_has_zero_leaks(self):
        text = "def add(a, b):\n    return a + b\n"
        self.assertEqual(scan_text(text), [])

    def test_aws_key_detected(self):
        self.assertIn(scanner_mod.CAT_SECRET,
                      self.categories(f"key = '{FAKE_AWS}'"))

    def test_github_token_detected(self):
        self.assertIn(scanner_mod.CAT_SECRET,
                      self.categories(f"token value {FAKE_GH}"))

    def test_private_key_block_detected(self):
        text = J(["-----BEGIN ", "PRIVATE", " KEY-----"])
        self.assertIn(scanner_mod.CAT_SECRET, self.categories(text))

    def test_credential_assignment_detected(self):
        text = J(["pass", "word = '", FAKE_PW, "'"])
        self.assertIn(scanner_mod.CAT_CREDENTIAL, self.categories(text))

    def test_placeholder_and_env_lookup_not_flagged(self):
        for text in (J(["pass", "word = 'example'"]),
                     J(["api", "_key = ''"]),
                     "import os\nvalue = os.environ['SOME_KEY']\n"):
            self.assertNotIn(scanner_mod.CAT_CREDENTIAL,
                             self.categories(text), text)

    def test_sensitive_row_marker_detected(self):
        self.assertIn(scanner_mod.CAT_SENSITIVE_ROW,
                      self.categories(f"row = {{'{SENSITIVE}': 1}}"))

    def test_restricted_marker_detected(self):
        self.assertIn(scanner_mod.CAT_RESTRICTED,
                      self.categories(f"# {COMPETITION} must not ship"))

    def test_marker_allowlist_path_exempts_markers_not_secrets(self):
        cfg = PublishConfig(marker_allowlist_paths=("docs/policy.md",))
        text = f"{COMPETITION}\n{FAKE_AWS}\n"
        cats = [f.category for f in
                scan_text(text, cfg, path="docs/policy.md")]
        self.assertNotIn(scanner_mod.CAT_RESTRICTED, cats)
        self.assertIn(scanner_mod.CAT_SECRET, cats)

    def test_proper_noun_only_when_injected_from_overlay(self):
        text = f"owner is {FAKE_NAME}\n"
        # 注入なしでは検出しない（固有名詞をコードに埋め込まない）
        self.assertNotIn(scanner_mod.CAT_PROPER_NOUN, self.categories(text))
        cfg = PublishConfig.from_overlay({"proper_nouns": [FAKE_NAME]})
        self.assertIn(scanner_mod.CAT_PROPER_NOUN,
                      self.categories(text, cfg))

    def test_overlay_unknown_key_rejected(self):
        with self.assertRaises(ValueError):
            PublishConfig.from_overlay({"surprise": []})

    def test_personal_path_detected(self):
        self.assertIn(scanner_mod.CAT_PERSONAL_PATH,
                      self.categories(f"path = '{FAKE_HOME}'"))

    def test_email_detected_but_example_domain_allowed(self):
        self.assertIn(scanner_mod.CAT_EMAIL, self.categories(FAKE_EMAIL))
        self.assertNotIn(scanner_mod.CAT_EMAIL,
                         self.categories("someone@example.com"))

    def test_findings_never_contain_secret_value(self):
        findings = scan_text(f"{FAKE_AWS}\n{FAKE_GH}\n")
        blob = json.dumps([f.to_dict() for f in findings])
        self.assertNotIn(FAKE_AWS, blob)
        self.assertNotIn(FAKE_GH, blob)

    def test_sha256_hex_not_flagged_as_entropy(self):
        digest = hashlib.sha256(b"hello").hexdigest()
        self.assertNotIn(scanner_mod.CAT_HIGH_ENTROPY,
                         self.categories(f"sha256: {digest}"))


class ScanTreeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_clean_tree_zero_leaks(self):
        write(self.root, "core.py", "VALUE = 1\n")
        write(self.root, "docs/readme.md", "# hello\n")
        report = scan_tree(self.root)
        self.assertTrue(report.is_clean, report.to_dict())
        self.assertEqual(report.files_scanned, 2)
        self.assertEqual(report.leak_count, 0)

    def test_forbidden_and_data_files_flagged(self):
        write(self.root, ".env", "X=1\n")
        write(self.root, "rows.csv", "a,b\n1,2\n")
        write(self.root, "ok.py", "VALUE = 1\n")
        report = scan_tree(self.root)
        cats = report.by_category()
        self.assertEqual(cats.get(scanner_mod.CAT_FORBIDDEN_FILE), 1)
        self.assertEqual(cats.get(scanner_mod.CAT_DATA_FILE), 1)
        self.assertFalse(report.is_clean)

    def test_allowed_data_file_not_flagged(self):
        write(self.root, "sample.csv", "a,b\n")
        cfg = PublishConfig(allowed_data_files=("sample.csv",))
        self.assertTrue(scan_tree(self.root, cfg).is_clean)

    def test_symlink_flagged_and_not_followed(self):
        outside = write(self.root, "outside.txt", FAKE_AWS)
        link_dir = self.root / "tree"
        link_dir.mkdir()
        os.symlink(outside, link_dir / "link.txt")
        report = scan_tree(link_dir)
        self.assertEqual(report.by_category().get(scanner_mod.CAT_SYMLINK), 1)
        self.assertEqual(report.files_scanned, 0)

    def test_missing_root_raises(self):
        with self.assertRaises(FileNotFoundError):
            scan_tree(self.root / "nope")

    def test_own_publish_package_scans_clean(self):
        publish_dir = (Path(__file__).resolve().parents[1]
                       / "agent_large" / "publish")
        report = scan_tree(publish_dir)
        self.assertTrue(report.is_clean, report.to_dict())


class ExtractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.src = self.base / "src"
        self.src.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_clean_extraction_excludes_history_and_private(self):
        write(self.src, "core.py", "VALUE = 1\n")
        write(self.src, ".git/config", "[core]\n")
        write(self.src, "__pycache__/core.pyc", "junk")
        write(self.src, ".env", "X=1\n")
        write(self.src, "private/notes.md", "secret notes\n")
        write(self.src, "rows.csv", "a,b\n")
        dest = self.base / "out"
        result = extract_clean(self.src, dest)
        self.assertTrue((dest / "core.py").is_file())
        for gone in (".git", "__pycache__", ".env", "private", "rows.csv"):
            self.assertFalse((dest / gone).exists(), gone)
        self.assertTrue(result.scan.is_clean)
        manifest = json.loads(
            (dest / "EXTRACTION_MANIFEST.json").read_text(encoding="utf-8"))
        self.assertFalse(manifest["history_included"])
        entry = manifest["files"][0]
        self.assertEqual(entry["path"], "core.py")
        self.assertEqual(entry["sha256"],
                         hashlib.sha256(b"VALUE = 1\n").hexdigest())
        # 除外パスはマニフェストに列挙しない（件数のみ）
        self.assertNotIn("excluded", manifest)
        self.assertGreaterEqual(manifest["excluded_count"], 1)
        self.assertIn(".git", result.excluded)

    def test_extraction_refuses_nonempty_dest_and_preserves_it(self):
        write(self.src, "core.py", "VALUE = 1\n")
        dest = self.base / "out"
        write(dest, "keep.txt", "do not touch\n")
        with self.assertRaises(ExtractionRefused):
            extract_clean(self.src, dest)
        self.assertEqual((dest / "keep.txt").read_text(encoding="utf-8"),
                         "do not touch\n")

    def test_extraction_with_leak_aborts_without_creating_dest(self):
        write(self.src, "core.py", f"key = '{FAKE_AWS}'\n")
        dest = self.base / "out"
        with self.assertRaises(ExtractionRefused):
            extract_clean(self.src, dest)
        self.assertFalse(dest.exists())
        # ステージング残骸も無い
        self.assertEqual([p.name for p in self.base.iterdir()], ["src"])

    def test_extraction_rejects_dest_inside_source(self):
        write(self.src, "core.py", "VALUE = 1\n")
        with self.assertRaises(ExtractionRefused):
            extract_clean(self.src, self.src / "out")

    def test_rollback_moves_aside_without_deleting(self):
        write(self.src, "core.py", "VALUE = 1\n")
        dest = self.base / "out"
        extract_clean(self.src, dest)
        aside = rollback_extraction(dest)
        self.assertFalse(dest.exists())
        self.assertTrue((aside / "core.py").is_file())

    def test_rollback_refuses_foreign_directory(self):
        other = self.base / "other"
        write(other, "file.txt", "x\n")
        with self.assertRaises(ExtractionRefused):
            rollback_extraction(other)
        self.assertTrue((other / "file.txt").is_file())


class PackageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.src = self.base / "src"
        write(self.src, "core.py", "VALUE = 1\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_package_generates_docs_and_locks_without_license(self):
        dest = self.base / "pkg"
        suites = [TestSuiteResult("unit", passed=10, failed=0, skipped=1),
                  TestSuiteResult("integration", passed=5, failed=1)]
        result = build_public_package(self.src, dest, test_suites=suites,
                                      components=["kernel", "verify"])
        for rel in ("README.md", "ARCHITECTURE.md",
                    "docs/adr/0001-template.md", "TEST_RESULTS.md",
                    "PUBLISH_LOCK.md", "PACKAGE_MANIFEST.json"):
            self.assertIn(rel, result.generated_files)
            self.assertTrue((dest / rel).is_file(), rel)
        self.assertTrue(result.publish_locked)
        self.assertTrue(result.scan.is_clean)
        self.assertEqual(result.gate.decision, GATE_DENY)
        self.assertEqual(result.gate.category, "LICENSE_UNDECIDED")
        results_md = (dest / "TEST_RESULTS.md").read_text(encoding="utf-8")
        self.assertIn("| **Total** | **15** | **1** | **1** | **17** |",
                      results_md)

    def test_package_with_license_waits_for_owner_approval(self):
        dest = self.base / "pkg"
        result = build_public_package(self.src, dest, license_name="MIT")
        self.assertFalse(result.publish_locked)
        self.assertTrue((dest / "LICENSE").is_file())
        self.assertFalse((dest / "PUBLISH_LOCK.md").exists())
        self.assertEqual(result.gate.decision, GATE_HOLD)
        approved = publish_gate("MIT", result.scan, user_approved=True)
        self.assertEqual(approved.decision, GATE_ALLOW)

    def test_gate_denies_dirty_scan_even_with_license(self):
        write(self.src, "bad.py", f"key = '{FAKE_AWS}'\n")
        dirty = scan_tree(self.src)
        gate = publish_gate("MIT", dirty, user_approved=True)
        self.assertEqual(gate.decision, GATE_DENY)
        self.assertEqual(gate.category, "LEAK_SCAN")

    def test_package_with_proper_noun_in_name_rolls_back(self):
        cfg = PublishConfig(proper_nouns=(FAKE_NAME,))
        dest = self.base / "pkg"
        with self.assertRaises(ExtractionRefused):
            build_public_package(self.src, dest, config=cfg,
                                 project_name=FAKE_NAME)
        self.assertFalse(dest.exists())
        asides = [p for p in self.base.iterdir()
                  if p.name.startswith("pkg.rollback-")]
        self.assertEqual(len(asides), 1)

    def test_publish_always_refused_no_external_path(self):
        with self.assertRaises(PublishRefused):
            publish(self.base / "pkg")

    def test_test_result_aggregation_and_validation(self):
        totals = aggregate_test_results(
            [TestSuiteResult("a", passed=3, failed=1, skipped=2)])
        self.assertEqual(totals["total"], 6)
        self.assertAlmostEqual(totals["pass_rate"], 0.75)
        with self.assertRaises(ValueError):
            TestSuiteResult("bad", passed=-1)


if __name__ == "__main__":
    unittest.main()
