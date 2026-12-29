"""T3 検証層 (VRF-01〜04) のテスト。

実行: cd ~/agent-workspace && python3 -I -m unittest tests.test_verify -v
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

OPS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   ".."))
sys.path.insert(0, OPS)

from agent_large.verify import (  # noqa: E402
    EvidenceSpec, EvidenceVerifier, validate_schema, decide_closure,
    DomainInvariantChecker, ShadowCase, ShadowEvaluator,
    LinterConfig, OutputLinter,
)


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.verifier = EvidenceVerifier()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, content):
        p = self.root / name
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")
        return str(p)

    def test_valid_file_verified_with_sha_and_size(self):
        path = self.write("out.txt", "hello\nworld\n")
        result = self.verifier.verify([EvidenceSpec(path, kind="text",
                                                    min_lines=2)])
        self.assertEqual(result.verdict, "verified")
        self.assertTrue(result.passed)
        ev = result.evidences[0]
        self.assertTrue(ev.verified)
        self.assertEqual(ev.size, len("hello\nworld\n"))
        self.assertEqual(ev.sha256,
                         hashlib.sha256(b"hello\nworld\n").hexdigest())

    def test_no_evidence_rejected_even_with_exit_zero(self):
        result = self.verifier.check_completion(0, [])
        self.assertEqual(result.verdict, "failed")
        self.assertIn("NO_EVIDENCE", result.codes())

    def test_missing_file_is_held_not_verified(self):
        result = self.verifier.verify(
            [EvidenceSpec(str(self.root / "nope.txt"))])
        self.assertEqual(result.verdict, "held")
        self.assertIn("MISSING", result.codes())

    def test_empty_and_whitespace_only_rejected(self):
        empty = self.write("empty.txt", "")
        blank = self.write("blank.txt", "  \n \n")
        self.assertIn("EMPTY", self.verifier.verify(
            [EvidenceSpec(empty, kind="text")]).codes())
        self.assertEqual(self.verifier.verify(
            [EvidenceSpec(blank, kind="text")]).verdict, "failed")

    def test_sha_and_size_mismatch(self):
        path = self.write("a.txt", "data")
        result = self.verifier.verify([EvidenceSpec(
            path, expected_sha256="0" * 64, expected_size=999)])
        self.assertEqual(result.verdict, "failed")
        self.assertIn("SHA_MISMATCH", result.codes())
        self.assertIn("SIZE_MISMATCH", result.codes())

    def test_expected_sha_match_case_insensitive(self):
        path = self.write("a.txt", "data")
        digest = hashlib.sha256(b"data").hexdigest().upper()
        result = self.verifier.verify(
            [EvidenceSpec(path, expected_sha256=digest)])
        self.assertTrue(result.passed)

    def test_nonzero_exit_fails_despite_good_evidence(self):
        path = self.write("a.txt", "data")
        result = self.verifier.check_completion(1, [EvidenceSpec(path)])
        self.assertEqual(result.verdict, "failed")
        self.assertIn("EXIT_NONZERO", result.codes())
        self.assertFalse(result.evidences[0].verified)

    def test_required_substring_and_line_bounds(self):
        path = self.write("a.txt", "one\ntwo\n")
        result = self.verifier.verify([EvidenceSpec(
            path, kind="text", min_lines=5,
            required_substrings=("missing-marker",))])
        self.assertIn("TOO_FEW_LINES", result.codes())
        self.assertIn("MISSING_SUBSTRING", result.codes())

    def test_json_schema_simple_and_nested(self):
        good = self.write("g.json", json.dumps(
            {"count": 3, "items": [{"id": 1}, {"id": 2}]}))
        schema = {"type": "dict", "required": ["count", "items"],
                  "properties": {
                      "count": {"type": "int", "min": 1},
                      "items": {"type": "list", "min_length": 1,
                                "items": {"id": "int"}}}}
        self.assertTrue(self.verifier.verify(
            [EvidenceSpec(good, kind="json", schema=schema)]).passed)
        bad = self.write("b.json", json.dumps({"count": 0, "items": []}))
        codes = self.verifier.verify(
            [EvidenceSpec(bad, kind="json", schema=schema)]).codes()
        self.assertIn("SCHEMA_MIN", codes)
        self.assertIn("SCHEMA_MIN_LENGTH", codes)

    def test_json_parse_error_and_required_keys(self):
        broken = self.write("x.json", "{not json")
        self.assertIn("JSON_PARSE", self.verifier.verify(
            [EvidenceSpec(broken, kind="json")]).codes())
        missing = self.write("y.json", json.dumps({"a": 1}))
        self.assertIn("SCHEMA_REQUIRED", self.verifier.verify(
            [EvidenceSpec(missing, kind="json",
                          required_keys=("a", "b"))]).codes())

    def test_schema_bool_is_not_int_and_enum_pattern(self):
        violations = validate_schema(
            {"n": True, "s": "xyz"},
            {"n": "int", "s": {"type": "str", "pattern": "^ab",
                               "enum": ["abc"]}})
        codes = [v.code for v in violations]
        self.assertIn("SCHEMA_TYPE", codes)
        self.assertIn("SCHEMA_PATTERN", codes)
        self.assertIn("SCHEMA_ENUM", codes)

    def test_csv_columns_rows_and_duplicates(self):
        good = self.write("g.csv", "id,value\n1,10\n2,20\n")
        self.assertTrue(self.verifier.verify([EvidenceSpec(
            good, kind="csv", required_columns=("id", "value"),
            min_rows=2, unique_column="id")]).passed)
        dup = self.write("d.csv", "id,value\n1,10\n1,20\n")
        self.assertIn("CSV_DUPLICATE", self.verifier.verify([EvidenceSpec(
            dup, kind="csv", unique_column="id")]).codes())
        ragged = self.write("r.csv", "id,value\n1\n")
        codes = self.verifier.verify([EvidenceSpec(
            ragged, kind="csv", required_columns=("id", "missing"),
            min_rows=5)]).codes()
        self.assertIn("CSV_RAGGED", codes)
        self.assertIn("CSV_MISSING_COLUMN", codes)
        self.assertIn("CSV_TOO_FEW_ROWS", codes)

    def test_path_escape_and_symlink_escape_rejected(self):
        inside = self.root / "inside"
        inside.mkdir()
        outside = self.write("outside.txt", "secret-ish")
        verifier = EvidenceVerifier(allowed_root=str(inside))
        self.assertIn("PATH_ESCAPE",
                      verifier.verify([EvidenceSpec(outside)]).codes())
        link = inside / "link.txt"
        os.symlink(outside, link)
        self.assertIn("PATH_ESCAPE",
                      verifier.verify([EvidenceSpec(str(link))]).codes())
        ok = inside / "ok.txt"
        ok.write_text("fine", encoding="utf-8")
        self.assertTrue(verifier.verify([EvidenceSpec(str(ok))]).passed)

    def test_record_hash_detects_tampering(self):
        path = self.write("a.txt", "data")
        result = self.verifier.verify([EvidenceSpec(path)])
        self.assertTrue(result.verify_record())
        result.verdict = "failed"
        self.assertFalse(result.verify_record())

    def test_mixed_held_and_failed_prefers_failed(self):
        bad = self.write("bad.txt", "")
        result = self.verifier.verify([
            EvidenceSpec(str(self.root / "missing.txt")),
            EvidenceSpec(bad, kind="text")])
        self.assertEqual(result.verdict, "failed")


class ClosureTest(unittest.TestCase):
    """事前レビュー修正L: 収束の閉じ方。"""

    def test_machine_goal_closes_only_when_verified(self):
        self.assertEqual(decide_closure(
            machine_verifiable=True, verified=True).status, "verified")
        self.assertEqual(decide_closure(
            machine_verifiable=True, verified=False,
            user_decision=True).status, "escalate")

    def test_non_machine_goal_closes_by_user_decision(self):
        self.assertEqual(decide_closure(
            machine_verifiable=False).status, "awaiting_user")
        self.assertEqual(decide_closure(
            machine_verifiable=False, user_decision=True).status, "verified")
        self.assertEqual(decide_closure(
            machine_verifiable=False,
            user_decision=False).status, "alternative_or_judge")

    def test_three_escalations_switch_to_alternative(self):
        self.assertEqual(decide_closure(
            machine_verifiable=True, escalations=3).status,
            "alternative_or_judge")


class InvariantTest(unittest.TestCase):
    def checker(self, constraints, domain="test-domain"):
        return DomainInvariantChecker(domain, constraints)

    def test_floor_pass_and_violation(self):
        c = self.checker([{"id": "floor", "field": "amount", "op": ">=",
                           "value": 100, "code": "BELOW_FLOOR",
                           "message": "下限を割っている"}])
        self.assertTrue(c.check({"amount": 100}).passed)
        report = c.check({"amount": 99})
        self.assertEqual(report.verdict, "FAIL")
        self.assertEqual(report.codes(), ["BELOW_FLOOR"])
        self.assertEqual(report.violations[0].actual, 99)
        self.assertEqual(report.violations[0].expected, 100)

    def test_zero_violations_across_all_days(self):
        c = self.checker([{"id": "no-viol", "field": "days[].violations",
                           "op": "==", "value": 0,
                           "code": "SCHEDULE_VIOLATION"}])
        self.assertTrue(c.check(
            {"days": [{"violations": 0}, {"violations": 0}]}).passed)
        report = c.check({"days": [{"violations": 0}, {"violations": 2}]})
        self.assertEqual(len(report.violations), 1)
        self.assertEqual(report.violations[0].field_path,
                         "$.days[1].violations")

    def test_missing_field_and_empty_collection_are_violations(self):
        c = self.checker([{"id": "x", "field": "days[].violations",
                           "op": "==", "value": 0}])
        self.assertIn("MISSING_FIELD", c.check({}).codes())
        # 対象が消えて違反0必須が素通りしない
        self.assertIn("MISSING_FIELD", c.check({"days": []}).codes())

    def test_optional_missing_field_passes(self):
        c = self.checker([{"id": "x", "field": "maybe", "op": ">=",
                           "value": 1, "required": False}])
        self.assertTrue(c.check({}).passed)
        self.assertFalse(c.check({"maybe": 0}).passed)

    def test_disjoint_and_contains_all(self):
        c = self.checker([
            {"id": "banned", "field": "exercises", "op": "disjoint",
             "value": ["banned_move"], "code": "BANNED_EXERCISE"},
            {"id": "must", "field": "exercises", "op": "contains_all",
             "value": ["safe_move"]}])
        self.assertTrue(c.check({"exercises": ["safe_move"]}).passed)
        report = c.check({"exercises": ["banned_move"]})
        self.assertIn("BANNED_EXERCISE", report.codes())
        self.assertEqual(len(report.violations), 2)

    def test_unique_and_count_and_sum(self):
        c = self.checker([
            {"id": "u", "field": "rows[].id", "op": "unique"},
            {"id": "n", "field": "rows[].id", "op": "count_ge", "value": 2},
            {"id": "s", "field": "rows[].amount", "op": "sum_le",
             "value_field": "budget"}])
        good = {"rows": [{"id": 1, "amount": 30}, {"id": 2, "amount": 40}],
                "budget": 100}
        self.assertTrue(c.check(good).passed)
        bad = {"rows": [{"id": 1, "amount": 80}, {"id": 1, "amount": 80}],
               "budget": 100}
        self.assertEqual(len(c.check(bad).violations), 2)  # unique + sum

    def test_aggregate_against_value_field(self):
        c = self.checker([{"id": "total", "field": "items[].amount",
                           "aggregate": "sum", "op": "<=",
                           "value_field": "budget"}])
        self.assertTrue(c.check(
            {"items": [{"amount": 10}, {"amount": 20}],
             "budget": 30}).passed)
        self.assertFalse(c.check(
            {"items": [{"amount": 10}, {"amount": 20}],
             "budget": 29}).passed)
        self.assertIn("MISSING_EXPECTED_FIELD", c.check(
            {"items": [{"amount": 1}]}).codes())

    def test_warning_does_not_fail(self):
        c = self.checker([{"id": "w", "field": "score", "op": ">=",
                           "value": 50, "severity": "warning"}])
        report = c.check({"score": 10})
        self.assertTrue(report.passed)
        self.assertEqual(len(report.warnings), 1)

    def test_type_mismatch_is_violation_not_crash(self):
        c = self.checker([{"id": "x", "field": "amount", "op": ">=",
                           "value": 100}])
        self.assertFalse(c.check({"amount": "150"}).passed)
        self.assertFalse(c.check({"amount": True}).passed)

    def test_invalid_config_fails_closed(self):
        with self.assertRaises(ValueError):
            self.checker([{"id": "x", "field": "a", "op": "approx",
                           "value": 1}])
        with self.assertRaises(ValueError):
            self.checker([{"id": "x", "field": "a", "op": ">="}])
        with self.assertRaises(ValueError):
            self.checker([
                {"id": "dup", "field": "a", "op": ">=", "value": 1},
                {"id": "dup", "field": "b", "op": ">=", "value": 1}])
        with self.assertRaises(ValueError):
            DomainInvariantChecker.from_config({"domain": "x"})

    def test_from_config(self):
        c = DomainInvariantChecker.from_config({
            "domain": "schedule",
            "constraints": [{"id": "v", "field": "violations",
                             "op": "all_eq_zero"}]})
        self.assertEqual(c.domain, "schedule")
        self.assertFalse(c.check({"violations": [0, 1]}).passed)
        self.assertTrue(c.check({"violations": [0, 0]}).passed)


def _cases(versions=("v1", "v2", "v3"), fn=lambda x: x * 2):
    return [ShadowCase(f"c{i}", i, expected=fn(i), input_version=v,
                       has_expected=True)
            for i, v in enumerate(versions, start=1)]


class ShadowTest(unittest.TestCase):
    def test_promotion_with_three_input_versions(self):
        report = ShadowEvaluator().evaluate(lambda x: x * 2, _cases())
        self.assertEqual(report.agreement_rate, 1.0)
        self.assertTrue(report.promotion_allowed)
        self.assertEqual(report.gate_reasons, [])

    def test_two_input_versions_block_promotion(self):
        report = ShadowEvaluator().evaluate(
            lambda x: x * 2, _cases(versions=("v1", "v2", "v2")))
        self.assertFalse(report.promotion_allowed)
        self.assertTrue(any("入力版不足" in r for r in report.gate_reasons))

    def test_mismatch_lowers_agreement_and_blocks(self):
        report = ShadowEvaluator().evaluate(lambda x: x * 2 + 1, _cases())
        self.assertEqual(report.agreement_rate, 0.0)
        self.assertFalse(report.promotion_allowed)

    def test_baseline_comparison(self):
        cases = [ShadowCase(f"c{i}", {"n": i}, input_version=v)
                  for i, v in enumerate(("v1", "v2", "v3"))]
        report = ShadowEvaluator().evaluate(
            lambda d: d["n"] + 1, cases, baseline=lambda d: d["n"] + 1)
        self.assertTrue(report.promotion_allowed)

    def test_no_reference_is_error_not_match(self):
        report = ShadowEvaluator().evaluate(
            lambda x: x, [ShadowCase("c1", 1)])
        self.assertEqual(report.error_count, 1)
        self.assertFalse(report.results[0].matched)

    def test_mutation_detected_and_original_untouched(self):
        def mutating(d):
            d["n"] = 999
            return d["n"]
        cases = [ShadowCase(f"c{i}", {"n": i}, expected=999,
                            input_version=v, has_expected=True)
                 for i, v in enumerate(("v1", "v2", "v3"))]
        report = ShadowEvaluator().evaluate(mutating, cases)
        self.assertEqual(report.mutation_count, 3)
        self.assertFalse(report.promotion_allowed)
        self.assertEqual([c.input["n"] for c in cases], [0, 1, 2])

    def test_dangerous_effect_and_duplicate_key_block(self):
        def candidate(x):
            return {"output": x * 2, "effects": [
                {"type": "external_send", "idempotency_key": "k1"}]}
        report = ShadowEvaluator(
            dangerous_effect_types=("external_send",)).evaluate(
                candidate, _cases())
        self.assertEqual(report.dangerous_effect_count, 3)
        self.assertEqual(report.dangerous_duplicate_count, 2)
        self.assertFalse(report.promotion_allowed)

    def test_unique_effect_keys_pass(self):
        def candidate(x):
            return {"output": x * 2, "effects": [
                {"type": "local_write", "idempotency_key": f"k{x}"}]}
        report = ShadowEvaluator(
            dangerous_effect_types=("external_send",)).evaluate(
                candidate, _cases())
        self.assertTrue(report.promotion_allowed)

    def test_candidate_exception_recorded_and_continues(self):
        def boom(x):
            if x == 2:
                raise RuntimeError("kaboom")
            return x * 2
        report = ShadowEvaluator().evaluate(boom, _cases())
        self.assertEqual(report.error_count, 1)
        self.assertEqual(report.matched, 2)
        self.assertFalse(report.promotion_allowed)

    def test_replay_from_ledger_records(self):
        records = [{"case_id": f"r{i}", "input": i, "expected": i * 2,
                    "input_version": v}
                   for i, v in enumerate(("v1", "v2", "v3"), start=1)]
        report = ShadowEvaluator().replay(lambda x: x * 2, records)
        self.assertTrue(report.promotion_allowed)
        with self.assertRaises(ValueError):
            ShadowEvaluator().replay(lambda x: x, [{"input": 1}])

    def test_numeric_tolerance(self):
        cases = [ShadowCase(f"c{i}", i, expected=i * 2 + 0.001,
                            input_version=v, has_expected=True)
                 for i, v in enumerate(("v1", "v2", "v3"))]
        strict = ShadowEvaluator().evaluate(lambda x: x * 2, cases)
        self.assertEqual(strict.agreement_rate, 0.0)
        tolerant = ShadowEvaluator(tolerance=0.01).evaluate(
            lambda x: x * 2, cases)
        self.assertTrue(tolerant.promotion_allowed)

    def test_too_few_cases_block(self):
        report = ShadowEvaluator().evaluate(
            lambda x: x * 2, _cases(versions=("v1", "v2")))
        self.assertTrue(any("ケース不足" in r for r in report.gate_reasons))


class LinterTest(unittest.TestCase):
    def lint(self, text, **kwargs):
        return OutputLinter().lint(text, **kwargs)

    def test_good_report_passes(self):
        text = ("件名: 検証結果の報告\n"
                "前提として、証拠検査（VRF-01）を実行しました。\n"
                "合格は10件でした（出典: 実行記録）。\n"
                "結論は合格です。\n"
                "⏭️\n"
                "✅着手済み: 次工程を開始しました\n")
        report = self.lint(text)
        self.assertTrue(report.passed, report.violations)

    def test_subject_missing(self):
        report = self.lint("いきなり本文です。\n")
        self.assertIn("SUBJECT_MISSING", report.codes())

    def test_empty_text(self):
        self.assertIn("EMPTY_TEXT", self.lint("  \n").codes())

    def test_numeric_without_source(self):
        text = "件名: 結果\n合格率は90%でした。\n"
        self.assertIn("NUMERIC_WITHOUT_SOURCE", self.lint(text).codes())

    def test_numeric_with_source_or_estimate_passes(self):
        text = ("件名: 結果\n"
                "合格率は90%でした（出典: 実行記録）。\n\n"
                "見込みは3件です［推測］。\n")
        self.assertNotIn("NUMERIC_WITHOUT_SOURCE", self.lint(text).codes())

    def test_date_and_time_not_numeric_claims(self):
        text = "件名: 予定\n期限は12月29日19時23分です。\n"
        self.assertNotIn("NUMERIC_WITHOUT_SOURCE", self.lint(text).codes())

    def test_abbrev_unexplained_every_occurrence(self):
        text = ("件名: 結果\n"
                "証拠検査（VRF-01）を実行し、VRF-01は合格でした。\n")
        report = self.lint(text)
        self.assertEqual(report.codes().count("ABBREV_UNEXPLAINED"), 1)

    def test_abbrev_first_mode_only_flags_first(self):
        text = "件名: 結果\nVRF-01とVRF-01を確認しました。\n"
        every = self.lint(text)
        self.assertEqual(every.codes().count("ABBREV_UNEXPLAINED"), 2)
        first = OutputLinter(LinterConfig(abbrev_mode="first")).lint(text)
        self.assertEqual(first.codes().count("ABBREV_UNEXPLAINED"), 1)

    def test_abbrev_explained_forms_and_exclusions(self):
        text = ("件名: 結果\n"
                "VRF-01（証拠検査）と、出力リンター（VRF-04）を使いました。\n"
                "`CODE-99` はコード内なので対象外です。\n")
        self.assertNotIn("ABBREV_UNEXPLAINED", self.lint(text).codes())
        known = OutputLinter(LinterConfig(
            known_abbreviations={"VRF-02": "不変制約"})).lint(
                "件名: 結果\n不変制約のVRF-02を確認しました。\n")
        self.assertNotIn("ABBREV_UNEXPLAINED", known.codes())

    def test_pending_marker_and_excused_line(self):
        bad = "件名: 結果\nTODO: あとで直す\n"
        self.assertIn("PENDING_UNPROCESSED", self.lint(bad).codes())
        ok = "件名: 結果\n未着手の項目は担当を決めて次工程で扱います。\n"
        self.assertNotIn("PENDING_UNPROCESSED", self.lint(ok).codes())

    def test_next_section_format(self):
        text = ("件名: 結果\n本文です。\n⏭️\n"
                "- これから検証する\n"
                "✅着手済み: 実装を開始\n")
        report = self.lint(text)
        self.assertIn("NEXT_LINE_FORMAT", report.codes())
        self.assertIn("PENDING_UNPROCESSED", report.codes())

    def test_forbidden_terms_and_required_sections(self):
        linter = OutputLinter(LinterConfig(
            forbidden_terms=("廃止ルールX",),
            required_sections=("前提", "結論"),
            require_next_section=True))
        report = linter.lint("件名: 結果\n廃止ルールXを使いました。\n")
        self.assertIn("FORBIDDEN_TERM", report.codes())
        self.assertIn("SECTION_MISSING", report.codes())
        self.assertIn("NEXT_SECTION_MISSING", report.codes())

    def test_pending_items_staleness(self):
        text = "件名: 結果\n本文です。\n"
        stale = self.lint(text, pending_items=[
            {"id": "t1", "state": "ready", "age_minutes": 30}])
        self.assertIn("PENDING_STALE", stale.codes())
        fresh = self.lint(text, pending_items=[
            {"id": "t1", "state": "ready", "age_minutes": 5},
            {"id": "t2", "state": "blocked-judge", "age_minutes": 999},
            {"id": "t3", "state": "running", "age_minutes": 999}])
        self.assertNotIn("PENDING_STALE", fresh.codes())


if __name__ == "__main__":
    unittest.main()
