"""P0-09: 公開物の分離と外部スキルの隔離・通信同意。

- 証拠置き場・停止記録・ジャーナル・スキル取得結果・対話本文が公開物へ入らない
  (配布レイアウトでの 抽出→パッケージ化→最終走査)。秘密は架空値のみ。
- GitHub 取得は明示同意なしに通信しない。
- 実隔離が成立しない環境では外部スキルを実行せず、承認カードも出さない。
  隔離が成立する環境の正常系は、成立しない環境では理由つきで skip する。
"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_large import skill as skl
from agent_large.publish import (ExtractionRefused, PublishConfig,
                                 build_public_package, scan_tree)
from agent_large.skill import (SandboxResult, SandboxTester, SkillCandidate,
                               SkillRegistry, audit_source, is_real_isolation,
                               probe_isolation)
from agent_large.skill import pipeline, run_pipeline

# 架空の固有名詞・秘密 (実在しない値)
FAKE_NAME = "Zorbaxia Quillfeather"
# 実行時に組み立てる (テスト自身のソースが走査に掛からないように)
FAKE_TOKEN = "ghp_" + "Zq7Lm2Xv9R" + "t4Bn8Kc3Wd" + "6Hs1Jf5Yp0" + "Aa2Ee"
FAKE_HOME = "/" + "home" + "/zorbaxia_q/work/notes.txt"
SHA = "a" * 40
BENIGN = "print(2 + 3)\n"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _isolation_probe():
    return probe_isolation()


class PublishLayoutTest(unittest.TestCase):
    """配布レイアウトに非公開物が混ざった状態から公開パッケージを作る。"""

    PRIVATE_FILES = (
        ".chronos-evidence/run-1/out.txt",
        ".chronos-evidence/artifacts/blob.txt",
        ".chronos-artifacts/result.txt",
        "private/ai/u1/operation-journal.local.json",
        "private/skill/manifest-2026-12-29.json",
        "agent_large/skill/manifest-2026-12-29.json",
        "skill-fetch/repo/mod.py",
        "dialogue-logs/turn-1.json",
        "disabled.json",
        "stop-2026-12-29.json",
        "operation-journal.json",
        "dialogue-turn-1.json",
        "work/pending.local.json",
    )

    def _build(self, tmp: Path, extra: dict | None = None):
        src = tmp / "src"
        _write(src, "README.md", "# demo\n")
        _write(src, "agent_large/mod.py", "def f():\n    return 1\n")
        for rel in self.PRIVATE_FILES:
            _write(src, rel, f"{FAKE_NAME} {FAKE_TOKEN} {FAKE_HOME}\n")
        for rel, text in (extra or {}).items():
            _write(src, rel, text)
        cfg = PublishConfig(proper_nouns=(FAKE_NAME,))
        return src, cfg

    def test_extract_package_final_scan_has_no_leaks(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src, cfg = self._build(tmp)
            result = build_public_package(src, tmp / "dist", cfg,
                                          license_name="MIT")
            dist = result.dest
            for rel in self.PRIVATE_FILES:
                self.assertFalse((dist / rel).exists(), rel)
            self.assertEqual(result.scan.leak_count, 0)
            # 独立した最終走査と、全ファイルへの文字列検索
            self.assertTrue(scan_tree(dist, cfg).is_clean)
            for path in dist.rglob("*"):
                if path.is_file():
                    text = path.read_text(encoding="utf-8", errors="replace")
                    for needle in (FAKE_NAME, FAKE_TOKEN, FAKE_HOME):
                        self.assertNotIn(needle, text, path.name)
            self.assertTrue((dist / "agent_large/mod.py").is_file())

    def test_leak_in_a_normal_file_is_still_refused(self):
        """陰性対照: 除外されない通常ファイルの混入は抽出ごと拒否される。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src, cfg = self._build(
                tmp, extra={"docs/notes.txt": f"owner: {FAKE_NAME}\n"})
            with self.assertRaises(ExtractionRefused):
                build_public_package(src, tmp / "dist", cfg, license_name="MIT")
            self.assertFalse((tmp / "dist").exists())

    def test_repository_gitignore_lists_evidence_and_skill_outputs(self):
        from agent_large.publish.excludes import (gitignore_entries,
                                                  render_gitignore_lines)
        root = Path(__file__).resolve().parent.parent
        entries = set(gitignore_entries(
            (root / ".gitignore").read_text(encoding="utf-8")))
        self.assertEqual(sorted(entries), sorted(set(render_gitignore_lines())))
        for needed in (".chronos-evidence/", ".chronos-artifacts/",
                       "skill-fetch/", "dialogue-logs/", "disabled.json",
                       "manifest-*.json", "operation-journal*"):
            self.assertIn(needed, entries)


class NetworkConsentTest(unittest.TestCase):
    def test_fetcher_default_does_not_communicate(self):
        fetcher = pipeline.GitHubFetcher()
        with mock.patch.object(pipeline.subprocess, "run",
                               side_effect=AssertionError("通信した")) as run:
            with self.assertRaises(pipeline.NetworkConsentRequired):
                fetcher.search(["q"])
            with self.assertRaises(pipeline.NetworkConsentRequired):
                fetcher.repo_meta("owner/repo")
            with self.assertRaises(pipeline.NetworkConsentRequired):
                fetcher.fetch_file("owner/repo", SHA, "a.py")
        run.assert_not_called()

    def test_truthy_non_bool_is_not_consent(self):
        self.assertFalse(pipeline.GitHubFetcher(network_consent="yes").network_consent)

    def test_main_without_flag_does_not_fetch_or_write(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(run_pipeline, "GitHubFetcher",
                                   side_effect=AssertionError("取得器を作った")):
                out = run_pipeline.main(out_dir=td)
            self.assertEqual(out["status"], "network-consent-required")
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_manifest_goes_to_private_dir_and_has_no_raw_exception(self):
        secret_text = "token=" + FAKE_TOKEN

        class Boom:
            def __init__(self, network_consent=False):
                self.network_consent = network_consent

            def search(self, *a, **k):
                return []

        def fake_run_candidate(fetcher, spec, *a, **k):
            raise RuntimeError(secret_text)

        pkg_dir = Path(run_pipeline.__file__).parent
        before = set(pkg_dir.glob("manifest-*.json"))
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(run_pipeline, "GitHubFetcher", Boom), \
                mock.patch.object(run_pipeline, "run_candidate",
                                  fake_run_candidate), \
                mock.patch.object(run_pipeline, "malicious_check",
                                  return_value={"total": 0}):
            run_pipeline.main(names={run_pipeline.SPECS[0]["name"]},
                              allow_network=True, out_dir=td)
            written = list(Path(td).glob("manifest-*.json"))
            self.assertEqual(len(written), 1)
            text = written[0].read_text(encoding="utf-8")
            self.assertNotIn(FAKE_TOKEN, text)
            self.assertIn("RuntimeError", text)
        self.assertEqual(set(pkg_dir.glob("manifest-*.json")), before)


class IsolationRequiredTest(unittest.TestCase):
    def test_run_refuses_without_bwrap_and_never_executes_python(self):
        audit = audit_source(BENIGN, "MIT", ("fs:tmp",))
        with mock.patch.object(skl, "bwrap_available", return_value=False), \
                mock.patch.object(skl.subprocess, "run",
                                  side_effect=AssertionError("実行した")) as run:
            for flag in (True, False):
                res = SandboxTester().run(BENIGN, audit, require_isolation=flag)
                self.assertFalse(res.passed)
                self.assertEqual(res.isolation, "refused")
        run.assert_not_called()

    def test_run_does_not_degrade_when_bwrap_fails(self):
        audit = audit_source(BENIGN, "MIT", ("fs:tmp",))
        failed = mock.Mock(returncode=1, stdout="",
                           stderr="bwrap: No permissions to create new namespace")
        with mock.patch.object(skl, "bwrap_available", return_value=True), \
                mock.patch.object(skl.subprocess, "run",
                                  return_value=failed) as run:
            res = SandboxTester().run(BENIGN, audit, require_isolation=False)
        self.assertFalse(res.passed)
        self.assertEqual(res.isolation, "refused")
        self.assertEqual(run.call_count, 1)  # 通常実行への再試行なし

    def test_approval_card_requires_real_isolation_result(self):
        audit = audit_source(BENIGN, "MIT", ("fs:tmp",))
        cand = SkillCandidate(name="demo", repo="owner/demo", sha=SHA,
                              license="MIT", stars=1,
                              declared_permissions=("fs:tmp",))
        reg = SkillRegistry(hashlib.sha256(b"t").hexdigest())
        forged = SandboxResult(True, "5\n", "", 0,
                               "bwrap-unshare-user+net+pid", 0.1)
        with self.assertRaises(PermissionError):
            reg.approval_card(cand, audit, forged)  # 手作りの合格結果
        for degraded in ("tmpdir-only(bwrap-unavailable)", "refused", "",
                         "bwrap-no-netns(netns-unavailable)"):
            res = SandboxResult(True, "5\n", "", 0, degraded, 0.1,
                                issuer=skl._ISSUER)
            with self.assertRaises(PermissionError, msg=degraded):
                reg.approval_card(cand, audit, res)
        self.assertEqual(reg._cards, {})

    def test_is_real_isolation(self):
        self.assertTrue(is_real_isolation("bwrap-unshare-user+net+pid"))
        for bad in ("", None, "refused", "tmpdir-only(no-bwrap)",
                    "bwrap-no-netns(netns-unavailable)"):
            self.assertFalse(is_real_isolation(bad))


class _FakeFetcher:
    """通信しない取得器。呼ばれた回数を数える。"""
    def __init__(self, files):
        self.files = files
        self.calls = 0

    def repo_meta(self, repo):
        self.calls += 1
        return {"stars": 1, "lic": "MIT", "branch": "main",
                "pushed": "2026-01-01T00:00:00Z", "sha": SHA}

    def license_spdx(self, repo, meta_spdx):
        self.calls += 1
        return "MIT", "fake"

    def tree_paths(self, repo, sha):
        self.calls += 1
        return list(self.files)

    def fetch_file(self, repo, sha, path):
        self.calls += 1
        return self.files[path]


SPEC = {"name": "demo", "repo": "owner/demo", "entry": "pkg/mod.py",
        "harness": "from pkg.mod import add\nprint(add(2, 3))\n"}
FILES = {"pkg/__init__.py": "", "pkg/mod.py": "def add(a, b):\n    return a + b\n"}


class ExternalSkillPipelineTest(unittest.TestCase):
    def test_unavailable_isolation_stops_before_any_fetch(self):
        fetcher = _FakeFetcher(FILES)
        reason = {"available": False, "bwrap_present": False,
                  "isolation": "refused", "reason": "隔離できません"}
        result, cand = pipeline.run_candidate(
            fetcher, SPEC, isolation_probe=lambda: reason)
        self.assertEqual(result["status"], "isolation-unavailable")
        self.assertEqual(result["reason"], "隔離できません")
        self.assertFalse(result["fetched"])
        self.assertIsNone(cand)
        self.assertEqual(fetcher.calls, 0)
        self.assertNotIn("isolated_activation", result)

    def test_isolated_normal_case_issues_card_without_output_bodies(self):
        probe = _isolation_probe()
        if not probe["available"]:
            self.skipTest("実隔離不可のため正常系未検証: " + probe["reason"])
        fetcher = _FakeFetcher(FILES)
        result, cand = pipeline.run_candidate(fetcher, SPEC)
        self.assertEqual(result["status"], "approved-pending", result)
        sandbox = result["sandbox"]
        self.assertTrue(sandbox["passed"])
        self.assertNotIn("stdout", sandbox)
        self.assertNotIn("stderr", sandbox)
        self.assertEqual(sandbox["stdout_len"], len("5\n"))
        card = result["isolated_activation"]["card"]
        self.assertTrue(is_real_isolation(card["isolation"]))
        self.assertIn("HOLD_FOR_USER_GATE", result["production_activation"])

    def test_probe_reports_reason_when_not_available(self):
        with mock.patch.object(skl, "bwrap_available", return_value=False):
            probe = probe_isolation()
        self.assertFalse(probe["available"])
        self.assertTrue(probe["reason"])
        self.assertEqual(probe["isolation"], "refused")


if __name__ == "__main__":
    unittest.main()
