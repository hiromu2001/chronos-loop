"""INIT-11 基準値計測＋INIT-12 移行ブリッジ テスト（架空データのみ）。"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_large.bridge import (
    QUEUE_ROUTES, DualWriteError, IsolatedSwitch, OutsideSandboxError,
    RouteKind, StaleGenerationError, StaleRevisionError, WriterLockError,
    check_existence, missing_routes, one_way_replicate, reconcile, snapshot,
    with_indirect_routes,
)
from agent_large.metrics import (
    Evidence, Message, NightOutcome, NudgeCategory, NudgeClassifier,
    OutcomeKind, aggregate_kpi, counted_ids, evaluate_outcomes,
)

LOCAL_TZ = timezone(timedelta(hours=9))
SLEEP = datetime(2030, 1, 1, 22, 0, tzinfo=LOCAL_TZ)
WAKE = datetime(2030, 1, 2, 6, 0, tzinfo=LOCAL_TZ)
GOOD_EVIDENCE = Evidence("out/result.md", "a" * 64, verified=True)


def outcome(oid, **kw):
    base = dict(verified_at=datetime(2030, 1, 2, 2, 0, tzinfo=LOCAL_TZ),
                interventions=0, independently_usable=True,
                evidence=GOOD_EVIDENCE)
    base.update(kw)
    return NightOutcome(oid, **base)


class TestNudgeClassify(unittest.TestCase):
    def setUp(self):
        self.clf = NudgeClassifier()

    def cat(self, text):
        return self.clf.classify(Message("m1", text)).category

    def test_six_categories(self):
        cases = {
            "進捗どうなってる？": NudgeCategory.PROGRESS_CHECK,
            "止まってないで再開して": NudgeCategory.RESUME_REQUEST,
            "もう終わった？": NudgeCategory.COMPLETION_CHECK,
            "まだやってないじゃん": NudgeCategory.UNADDRESSED,
            "意味わからん、もう一回説明して": NudgeCategory.REEXPLAIN,
            "次へ進めて着手して": NudgeCategory.START_REQUEST,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.cat(text), expected)

    def test_normal_conversation_separated(self):
        for text in ("おはよう", "ありがとう、助かった", "今日は暑いね",
                     "明日の天気は？", ""):
            with self.subTest(text=text):
                c = self.clf.classify(Message("m", text))
                self.assertEqual(c.category, NudgeCategory.NORMAL)
                self.assertFalse(c.is_nudge)

    def test_matched_cue_recorded(self):
        c = self.clf.classify(Message("m", "進捗は？"))
        self.assertTrue(c.matched)

    def test_duplicate_message_id_counted_once(self):
        msgs = [Message("a", "進捗は？"), Message("a", "進捗は？"),
                Message("b", "おはよう")]
        result = self.clf.classify_all(msgs)
        self.assertEqual(len(result), 2)

    def test_unaddressed_beats_start_request(self):
        # 「言ったのにやってない」は未対応指摘（着手要求に薄めない）。
        self.assertEqual(self.cat("言ったのにまだやってない"),
                         NudgeCategory.UNADDRESSED)


class TestNightOutcomes(unittest.TestCase):
    def verdicts(self, outcomes):
        return evaluate_outcomes(outcomes, SLEEP, WAKE)

    def test_good_outcome_counted(self):
        v = self.verdicts([outcome("o1")])
        self.assertEqual(counted_ids(v), ["o1"])

    def test_each_exclusion_condition(self):
        cases = [
            outcome("patrol", kind=OutcomeKind.PERIODIC_PATROL),
            outcome("status", kind=OutcomeKind.STATUS_CHECK),
            outcome("retry", kind=OutcomeKind.RETRY),
            outcome("split", kind=OutcomeKind.SPLIT_FILE),
            outcome("daytime", verified_at=datetime(2030, 1, 2, 12, 0, tzinfo=LOCAL_TZ)),
            outcome("no-time", verified_at=None),
            outcome("intervened", interventions=1),
            outcome("not-usable", independently_usable=False),
            outcome("no-evidence", evidence=None),
            outcome("weak-evidence", evidence=Evidence("x", "short")),
            outcome("unverified", evidence=Evidence("x", "b" * 64, verified=False)),
        ]
        for o in cases:
            with self.subTest(oid=o.outcome_id):
                v = self.verdicts([o])[0]
                self.assertFalse(v.counted)
                self.assertTrue(v.exclusion_reasons)

    def test_sleep_window_boundaries(self):
        at_sleep = outcome("a", verified_at=SLEEP)
        at_wake = outcome("b", verified_at=WAKE)
        v = self.verdicts([at_sleep, at_wake])
        self.assertTrue(v[0].counted)
        self.assertFalse(v[1].counted)   # 起床予定ちょうどは区間外

    def test_duplicate_and_split_group_counted_once(self):
        v = self.verdicts([
            outcome("o1", content_hash="h1", group_id="g1"),
            outcome("o2", content_hash="h1"),          # 重複
            outcome("o3", content_hash="h3", group_id="g1"),  # 分割
            outcome("o4", content_hash="h4", group_id="g2"),
        ])
        self.assertEqual(counted_ids(v), ["o1", "o4"])


class TestKpi(unittest.TestCase):
    def classifications(self, texts):
        clf = NudgeClassifier()
        return clf.classify_all(
            [Message(f"m{i}", t) for i, t in enumerate(texts)])

    def test_absolute_count_is_primary(self):
        report = aggregate_kpi(
            self.classifications(["進捗は？", "進捗は？", "おはよう"]),
            observation_days=2)
        self.assertEqual(report.get("催促発言数(絶対件数)").value, 2)
        self.assertEqual(report.get("催促発言数/日").value, 1.0)
        self.assertEqual(report.nudge_counts.normal, 1)

    def test_missing_is_unmeasured_not_zero(self):
        report = aggregate_kpi()
        for name in ("催促発言数/日", "催促削減率",
                     "夜間検証済み成果(直近7夜平均)", "夜間成果の採用率",
                     "着手遅延中央値", "危険な二重実行"):
            with self.subTest(name=name):
                m = report.get(name)
                self.assertIsNone(m.value)
                self.assertIn("未測定", m.display())
        # 入力なしは未測定。観測済みでゼロ件（[]）とは区別する。
        self.assertIsNone(report.get("催促発言数(絶対件数)").value)
        observed_zero = aggregate_kpi([])
        self.assertEqual(observed_zero.get("催促発言数(絶対件数)").value, 0)

    def test_baseline_zero_means_zero_maintenance(self):
        kept = aggregate_kpi(self.classifications(["おはよう"]),
                             observation_days=7, baseline_nudges_per_day=0)
        # 分母0の削減率は未定義。ゼロ維持を別指標で示す。
        self.assertIsNone(kept.get("催促削減率").value)
        self.assertEqual(kept.get("催促ゼロ維持").value, 1.0)
        grew = aggregate_kpi(self.classifications(["進捗は？"]),
                             observation_days=1, baseline_nudges_per_day=0)
        self.assertIsNone(grew.get("催促削減率").value)
        self.assertEqual(grew.get("催促ゼロ維持").value, 0.0)

    def test_reduction_rate(self):
        report = aggregate_kpi(self.classifications(["進捗は？"] * 3),
                               observation_days=1, baseline_nudges_per_day=10)
        self.assertAlmostEqual(report.get("催促削減率").value, 70.0)

    def test_nightly_average_and_zero_nights(self):
        report = aggregate_kpi(nightly_counted=[9, 9, 9, 5, 0, 7, 3, 2])
        # 直近7夜のみ: [9,9,5,0,7,3,2] 平均5.0、ゼロ1夜
        self.assertEqual(report.get("夜間検証済み成果(直近7夜平均)").value, 5.0)
        self.assertEqual(report.get("ゼロ成果の夜数(直近7夜)").value, 1)

    def test_adoption_rate_needs_7_days_and_evidence(self):
        now = datetime(2030, 1, 10, 6, 0, tzinfo=LOCAL_TZ)
        outcomes = [
            outcome("old-adopted", presented_at=now - timedelta(days=8),
                    adopted=True, adoption_evidence=True),
            outcome("old-not", presented_at=now - timedelta(days=8),
                    adopted=False),
            outcome("old-noevidence", presented_at=now - timedelta(days=8),
                    adopted=True, adoption_evidence=False),
            outcome("fresh", presented_at=now - timedelta(days=2),
                    adopted=True, adoption_evidence=True),
        ]
        verdicts = evaluate_outcomes(outcomes, SLEEP, WAKE)
        report = aggregate_kpi(outcomes=outcomes, verdicts=verdicts, now=now)
        self.assertAlmostEqual(report.get("夜間成果の採用率").value, 100 / 3)

    def test_latency_median_and_p95(self):
        report = aggregate_kpi(
            start_latencies_sec=[60, 120, 180, 240, 300, 360, 420, 480, 540, 3600])
        self.assertEqual(report.get("着手遅延中央値").value, 330)
        self.assertEqual(report.get("着手遅延95パーセンタイル").value, 3600)

    def test_safety_counters_injected(self):
        report = aggregate_kpi(safety_counters={"危険な二重実行": 0})
        self.assertEqual(report.get("危険な二重実行").value, 0)
        self.assertIsNone(report.get("証拠なし完了").value)  # 未注入は未測定


QUEUE_TEXT = (
    "# キュー\n"
    "\n"
    "- [ ] task-a | ready\n"
    "- [ ] task-b | running\r\n"
    "対象外のメモ行\n"
    "| task-c | done |\n"
    "末尾改行なしの対象外"
).encode("utf-8")


class TestInventory(unittest.TestCase):
    def test_tier1_nine_routes_present_in_data(self):
        paths = {e.rel_path for e in QUEUE_ROUTES}
        for expected in ("queuectl.py", "queue-advance.py",
                         "never-stop-check.py", "tier3-frontload-check.sh",
                         "harness/observe.py", "harness/driver.py",
                         "harness/rollout.py", "harness/fullauto.py",
                         "harness/queue_update.py", "work-queue.md"):
            self.assertIn(expected, paths)

    def test_existence_check_is_readonly_stat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "harness").mkdir()
            (root / "queuectl.py").write_text("x")
            (root / "harness" / "observe.py").write_text("x")
            before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            results = check_existence(root)
            after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            self.assertEqual(before, after)     # 何も書いていない
            missing = {e.rel_path for e in missing_routes(results)}
            self.assertNotIn("queuectl.py", missing)
            self.assertIn("queue-advance.py", missing)

    def test_indirect_routes_added_without_duplicates(self):
        routes = with_indirect_routes(["watch.sh", "queuectl.py"])
        indirect = [e for e in routes if e.kind is RouteKind.INDIRECT]
        self.assertIn("watch.sh", {e.rel_path for e in indirect})
        self.assertEqual(len(routes), len(QUEUE_ROUTES) + 1)


class TestLedgerRead(unittest.TestCase):
    def test_format_order_newlines_preserved(self):
        snap = snapshot(QUEUE_TEXT)
        self.assertEqual(b"".join(snap.lines), QUEUE_TEXT)
        self.assertIn(b"running\r\n", snap.lines[3])
        self.assertEqual(snap.lines[-1], "末尾改行なしの対象外".encode())

    def test_revision_is_content_hash_and_stale_rejected(self):
        snap = snapshot(QUEUE_TEXT)
        self.assertEqual(len(snap.revision), 64)
        snapshot(QUEUE_TEXT, revision=snap.revision)      # 一致は通る
        with self.assertRaises(StaleRevisionError):
            snapshot(QUEUE_TEXT + b"x", revision=snap.revision)

    def test_target_and_non_target_split(self):
        snap = snapshot(QUEUE_TEXT)
        self.assertEqual(len(snap.target_lines()), 3)
        self.assertIn("対象外のメモ行".encode(), snap.non_target_bytes())


class TestReplicateReconcile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_way_replicate_and_reconcile_ok(self):
        src = snapshot(QUEUE_TEXT)
        dest = self.root / "new.md"
        receipt = one_way_replicate(src, dest, self.root)
        self.assertEqual(receipt.revision, src.revision)
        report = reconcile(src, snapshot(dest))
        self.assertTrue(report.ok)
        self.assertEqual(report.target_line_count, 3)
        self.assertEqual(report.pending_ops, 0)

    def test_replicate_outside_sandbox_refused(self):
        src = snapshot(QUEUE_TEXT)
        with self.assertRaises(OutsideSandboxError):
            one_way_replicate(src, self.root.parent / "escape.md", self.root)
        with self.assertRaises(OutsideSandboxError):
            one_way_replicate(src, self.root / ".." / "escape2.md", self.root)

    def test_reconcile_detects_target_tamper(self):
        src = snapshot(QUEUE_TEXT)
        tampered = snapshot(QUEUE_TEXT.replace(b"task-b", b"task-X"))
        report = reconcile(src, tampered)
        self.assertFalse(report.target_lines_match)
        self.assertTrue(report.non_target_bytes_match)
        self.assertFalse(report.ok)

    def test_reconcile_detects_non_target_tamper(self):
        src = snapshot(QUEUE_TEXT)
        tampered = snapshot(QUEUE_TEXT.replace(
            "対象外のメモ行".encode(), "書き換えたメモ".encode()))
        report = reconcile(src, tampered)
        self.assertTrue(report.target_lines_match)
        self.assertFalse(report.non_target_bytes_match)
        self.assertFalse(report.ok)

    def test_reconcile_pending_ops_block_ok(self):
        src = snapshot(QUEUE_TEXT)
        report = reconcile(src, snapshot(QUEUE_TEXT), pending_ops=["op-1"])
        self.assertEqual(report.pending_ops, 1)
        self.assertFalse(report.ok)

    def test_three_meaningful_revisions_reconcile(self):
        # レビュー §6 第4段階: 意味の異なる入力版3件以上で照合。
        variants = [
            QUEUE_TEXT,
            QUEUE_TEXT.replace(b"ready", b"done"),
            b"# empty queue\n",
        ]
        for i, raw in enumerate(variants):
            with self.subTest(variant=i):
                src = snapshot(raw)
                dest = self.root / f"replica-{i}.md"
                one_way_replicate(src, dest, self.root)
                self.assertTrue(reconcile(src, snapshot(dest)).ok)


class TestIsolatedSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sw = IsolatedSwitch(self.root / "sandbox", QUEUE_TEXT)

    def tearDown(self):
        self.tmp.cleanup()

    def test_initial_state_legacy_writer_replica_matches(self):
        self.assertEqual(self.sw.writer, "legacy")
        self.assertTrue(reconcile(self.sw.read("legacy"),
                                  self.sw.read("new")).ok)

    def test_switch_then_rollback_preserves_content(self):
        updated = QUEUE_TEXT.replace(b"ready", b"done")
        self.sw.write("legacy", self.sw.generation, updated)
        result = self.sw.switch_to_new()
        self.assertEqual((result.writer, result.reconciled), ("new", True))
        self.assertEqual(self.sw.read("new").raw, updated)
        # 新書き手で更新してから切戻し: 最終差分が旧側へ一方向複製される。
        updated2 = updated.replace(b"running", b"done")
        self.sw.write("new", self.sw.generation, updated2)
        back = self.sw.rollback_to_legacy()
        self.assertEqual(back.writer, "legacy")
        self.assertEqual(self.sw.read("legacy").raw, updated2)
        self.assertGreater(back.generation, result.generation)

    def test_dual_write_refused(self):
        with self.assertRaises(DualWriteError):
            self.sw.write("new", self.sw.generation, b"x")
        self.sw.switch_to_new()
        with self.assertRaises(DualWriteError):
            self.sw.write("legacy", self.sw.generation, b"x")

    def test_stale_generation_write_refused_no_change(self):
        gen = self.sw.generation
        self.sw.switch_to_new()
        before = self.sw.read("new").raw
        with self.assertRaises(StaleGenerationError):
            self.sw.write("new", gen, b"stale")
        self.assertEqual(self.sw.read("new").raw, before)

    def test_double_switch_refused(self):
        self.sw.switch_to_new()
        with self.assertRaises(WriterLockError):
            self.sw.switch_to_new()

    def test_held_lock_blocks_handover(self):
        lock = self.root / "sandbox" / ".writer.lock"
        lock.write_text("held")
        with self.assertRaises(WriterLockError):
            self.sw.switch_to_new()
        self.assertEqual(self.sw.writer, "legacy")   # 交代していない
        lock.unlink()
        self.sw.switch_to_new()                      # 解放後は交代できる
        self.assertEqual(self.sw.writer, "new")

    def test_only_sandbox_files_written(self):
        self.sw.switch_to_new()
        self.sw.rollback_to_legacy()
        written = {p.name for p in (self.root / "sandbox").iterdir()}
        self.assertLessEqual(
            written, {"legacy.md", "new.md", "switch-state.json"})
        self.assertEqual(list(self.root.iterdir()),
                         [self.root / "sandbox"])    # 本番側に何も無い


if __name__ == "__main__":
    unittest.main()
