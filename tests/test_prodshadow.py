"""本番シャドウ接続の試験: 本番不変・差分一致・冪等・集計のみ。"""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_large.prodshadow import build_baseline, independent_scan, run_cycle
from agent_large.prodshadow.__main__ import drill

LOCAL_TZ = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime(2030, 1, 15, 20, 0, tzinfo=LOCAL_TZ)
QUEUE = """# 作業キュー
- a | running | 作業A | 次 | x | 2030-01-15T21:00 cron-a | -
- b | blocked-gate | 作業B | ユーザー了承待ち | ユーザー | 2030-01-15T21:00 cron-a | -
- c | done | 済 | - | x | - | -
"""
# queue-advance の最小スタブ（scan の意味は runner 側と独立に定義）
STUB = '''
import datetime as dt, re
LOCAL_TZ = dt.timezone(dt.timedelta(hours=9))
ROW = re.compile(r"^- ([\\w-]+) \\| (ready|running|scheduled|blocked-judge|blocked-limit|blocked-gate|blocked-user-fact|done) \\| (.*)$")
def scan(qtext, now):
    out = []
    for line in qtext.splitlines():
        m = ROW.match(line)
        if not m: continue
        qid, state, rest = m.groups()
        if state == "done": continue
        tm = re.search(r"(\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2})\\s+([\\w-]+)", rest)
        when = dt.datetime.fromisoformat(tm.group(1)).replace(tzinfo=LOCAL_TZ) if tm else None
        if state.startswith("blocked-") and when and when < now:
            out.append(("NG","blocked期限切れ",qid,""))
        elif when and when + dt.timedelta(minutes=15) < now:
            out.append(("NG","期限超過",qid,""))
        if re.search(r"(Tier1|tier1)[^|]{0,30}(待ち|まで|承認なし|明示承認|復活|再審査|ゲート)", rest) and not re.search(r"(Tier2|tier2|Tier3|tier3|代替|並行|judge-chain|待たない|待たず)", rest, re.I):
            out.append(("NG","Tier1単独滞留",qid,""))
        if re.search(r"(?i:(?:Research)?提出禁止|submit禁止)", rest):
            out.append(("NG","提出禁止文言残存",qid,""))
        if state == "ready":
            out.append(("INFO","ready即着手",qid,""))
    return out
'''


def _ref_sha(ops):
    import hashlib
    return hashlib.sha256((ops / "queue-advance.py").read_bytes()).hexdigest()


class ProdShadowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ops = Path(self.tmp.name) / "ops"
        self.state = Path(self.tmp.name) / "state"
        self.ops.mkdir()
        (self.ops / "work-queue.md").write_text(QUEUE, encoding="utf-8")
        (self.ops / "queue-advance.py").write_text(STUB, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_cycle_prod_unchanged_and_agreement(self):
        before = (self.ops / "work-queue.md").read_bytes()
        # 参照実装は事前承認したSHAと一致するバイト列だけを隔離して実行する
        r = run_cycle(self.ops, self.state, NOW,
                      approved_reference_sha256=_ref_sha(self.ops))
        self.assertEqual(before, (self.ops / "work-queue.md").read_bytes())
        self.assertEqual(r.reference_status, "ok")
        self.assertTrue(r.effects_measured)
        self.assertEqual(r.reference_effects, [])
        # 試験用の最小ops環境には本番の経路がないため routes_missing だけが残る
        # (経路欠落は失敗理由に反映される。R16 第3回)
        self.assertEqual([x.split(":")[0] for x in r.failure_reasons()],
                         ["routes_missing"])
        self.assertTrue(r.prod_unchanged)
        self.assertTrue(r.replica_ok)
        self.assertEqual(r.queue_rows, 3)
        self.assertEqual(r.shadow_matched, r.shadow_cases)
        self.assertEqual(r.shadow_input_versions, 3)
        self.assertEqual(r.frontload_subtasks, 6)  # 待機2件×3分岐
        self.assertTrue((self.state / "next-actions.shadow.md").is_file())

    def test_ledger_idempotent_same_minute(self):
        approved = _ref_sha(self.ops)
        run_cycle(self.ops, self.state, NOW, approved_reference_sha256=approved)
        r2 = run_cycle(self.ops, self.state, NOW,
                       approved_reference_sha256=approved)
        self.assertFalse(r2.ledger_appended)
        lines = (self.state / "shadow-ledger.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)

    def test_killswitch(self):
        self.state.mkdir(parents=True)
        (self.state / "enabled.shadow").write_text("0")
        with self.assertRaises(RuntimeError):
            run_cycle(self.ops, self.state, NOW)

    def test_independent_scan_kinds(self):
        q = QUEUE + "- d | ready | 探針 | 着手 | x | - | -\n"
        kinds = {(lvl, k, i) for lvl, k, i in independent_scan(q, NOW)}
        self.assertIn(("INFO", "ready即着手", "d"), kinds)

    def test_drill_switch_rollback_rejects(self):
        d = drill(self.state, QUEUE.encode())
        self.assertTrue(d["ok"])
        self.assertEqual(d["final_writer"], "legacy")

    def test_baseline_aggregate_only(self):
        home = Path(self.tmp.name) / "home"
        (home / "memory").mkdir(parents=True)
        (home / "memory/2030-01-15.md").write_text("x\n", encoding="utf-8")
        (self.ops / "feedback-log.md").write_text(
            "| 2030-01-14 10:00 | F6 | 注意 | 説明少なすぎ詳しく説明して | - |\n"
            "| 2029-12-18 10:00 | F6 | 注意 | 窓外 | - |\n", encoding="utf-8")
        b = build_baseline(self.ops, home, dt.date(2030, 1, 15))
        self.assertEqual(b["window"]["start"], "2030-01-02")
        self.assertEqual(b["window"]["end"], "2030-01-15")
        self.assertEqual(b["window"]["days"], 14)
        self.assertIn("timezone", b["window"])
        self.assertEqual(b["sources"]["feedback_log"]["rows"], 1)
        blob = json.dumps(b, ensure_ascii=False)
        self.assertNotIn("説明少なすぎ", blob)  # 本文は保存しない
        self.assertTrue(b["unmeasured"])


if __name__ == "__main__":
    unittest.main()
