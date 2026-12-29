"""P0-2 公開走査0件化と、走査器の検出力が落ちていないことの回帰テスト。

偽の秘密・架空メール・マーカーは断片から組み立て、このファイル自体を自己検出させない。
候補ツリーの走査は既定設定(許可リストなし・tests除外なし・検出規則の無効化なし)で行う。
"""
import tempfile
import unittest
from pathlib import Path

from agent_large.publish import PublishConfig, scan_text, scan_tree
from agent_large.publish import scanner as sc

ROOT = Path(__file__).resolve().parent.parent


def J(*parts):
    return "".join(parts)


class TestCandidateTreeIsClean(unittest.TestCase):
    def test_default_scan_has_zero_leaks(self):
        report = sc_scan_default()
        self.assertEqual(report.leak_count, 0,
                         [f.to_dict() for f in report.findings])
        self.assertTrue(report.is_clean)
        self.assertGreater(report.files_scanned, 100)

    def test_scan_covers_tests_and_docs_without_allowlist(self):
        cfg = PublishConfig()
        self.assertEqual(cfg.marker_allowlist_paths, ())
        self.assertEqual(cfg.allowed_data_files, ())
        self.assertEqual(cfg.extra_exclude_patterns, ())
        self.assertTrue(cfg.entropy_check)
        names = {p.name for p in (ROOT / "tests").glob("test_*.py")}
        self.assertIn("test_safety.py", names)  # tests は走査対象に含まれる(一括除外なし)


def sc_scan_default():
    return scan_tree(ROOT)


class TestScannerPowerNotReduced(unittest.TestCase):
    """既定設定の走査器が、断片から組み立てた各種の漏洩を検出し続けること。"""

    def categories(self, text, path="sample.txt"):
        return {f.category for f in scan_text(text, PublishConfig(), path=path)}

    def test_rule_tables_not_shrunk(self):
        self.assertGreaterEqual(len(sc._SECRET_PATTERNS), 10)
        self.assertGreaterEqual(len(sc._SENSITIVE_MARKERS), 6)
        self.assertGreaterEqual(len(sc._RESTRICTED_MARKERS), 5)
        self.assertGreaterEqual(len(sc._PERSONAL_PATH_PATTERNS), 4)
        self.assertTrue(PublishConfig().entropy_check)

    def test_detects_secret_shapes(self):
        samples = {
            "aws": J("AK", "IA", "ABCDEFGHIJKLMNOP"),
            "gh": J("gh", "p_", "a1B2c3D4e5F6g7H8i9J0k1L2"),
            "pem": J("-----BEGIN ", "PRIVATE", " KEY-----"),
            "bearer": J("Authorization: Bearer ", "abcdefghijklmnop1234567890"),
        }
        for name, text in samples.items():
            with self.subTest(name=name):
                self.assertIn(sc.CAT_SECRET, self.categories(text))

    def test_detects_credential_assignment_and_url_password(self):
        self.assertIn(sc.CAT_CREDENTIAL,
                      self.categories(J("pass", "word = 'correct-horse-99'")))
        self.assertIn(sc.CAT_SECRET,
                      self.categories(J("https://user:", "hunter2pw", "@host.example/x")))

    def test_detects_email_phone_and_personal_paths(self):
        self.assertIn(sc.CAT_EMAIL, self.categories(J("person", "@", "corp-site.example.jp")))
        self.assertIn(sc.CAT_PHONE, self.categories(J("090", "-1234-", "5678")))
        self.assertIn(sc.CAT_PERSONAL_PATH,
                      self.categories(J("/", "home", "/someuser/project/file.py")))
        self.assertNotIn(sc.CAT_EMAIL, self.categories(J("a", "@", "example.com")))

    def test_detects_markers_in_code_docs_and_tests_paths(self):
        row = J("subject", "_id") + " = 1"
        restricted = J("Restricted", " Data") + " rows"
        for path in ("agent_large/x.py", "docs/a.md", "tests/test_x.py"):
            with self.subTest(path=path):
                self.assertIn(sc.CAT_SENSITIVE_ROW, self.categories(row, path))
                self.assertIn(sc.CAT_RESTRICTED, self.categories(restricted, path))
        self.assertIn(sc.CAT_SENSITIVE_ROW, self.categories(J("機微", "レコード行") + "を出力"))
        self.assertIn(sc.CAT_RESTRICTED, self.categories(J("個別", "予測") + "を送る"))

    def test_detects_injected_proper_nouns_and_entropy(self):
        cfg = PublishConfig(proper_nouns=(J("Alice", "Exampleton"),))
        found = scan_text("by " + J("Alice", "Exampleton"), cfg, path="a.md")
        self.assertEqual([f.category for f in found], [sc.CAT_PROPER_NOUN])
        token = J("aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY", "3zA5bC7")
        self.assertIn(sc.CAT_HIGH_ENTROPY, self.categories("value " + token))

    def test_tree_scan_still_flags_forbidden_files_and_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".env").write_text("x\n", encoding="utf-8")
            (root / "rows.csv").write_text("a,b\n", encoding="utf-8")
            (root / "leak.py").write_text(J("subject", "_id") + " = 1\n", encoding="utf-8")
            (root / "link").symlink_to(root / "leak.py")
            report = scan_tree(root)
            self.assertEqual({f.category for f in report.findings},
                             {sc.CAT_FORBIDDEN_FILE, sc.CAT_DATA_FILE,
                              sc.CAT_SENSITIVE_ROW, sc.CAT_SYMLINK})

    def test_scanner_would_catch_a_regression_in_the_candidate(self):
        """候補ツリーのコピーへ漏洩を1行足すと leaks>0 になる(0件は走査器が効いている状態)。"""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "tests").mkdir()
            (root / "tests" / "t.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(scan_tree(root).leak_count, 0)
            (root / "tests" / "t.py").write_text(
                "x = '" + J("gh", "p_", "a1B2c3D4e5F6g7H8i9J0k1L2") + "'\n", encoding="utf-8")
            self.assertEqual(scan_tree(root).leak_count, 1)


if __name__ == "__main__":
    unittest.main()
