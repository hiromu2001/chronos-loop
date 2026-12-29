"""VRF-03 Shadow & Replay Evaluator (シャドウ並行・再現試験器).

設計 §C VRF-03: 新自動化ロジックや外部スキルをいきなり本番適用せず、
本番入力のコピーに対して副作用ゼロで並走評価し、独立判定一致率100%・
危険重複0を確認する。昇格ゲートは「3入力版以上一致で解禁」。

副作用ゼロの担保範囲 (正直な境界):
- 入力は深いコピーを渡すので、候補が入力を書き換えても元の入力は汚れない。
  コピー側の書き換え自体は mutation として検出・記録する。
- 候補が宣言した効果 (effects) のうち、危険種別と冪等キー重複を検出する。
- 候補関数が内部で外部へ書き込むこと自体はこの層では止められない。
  完全な隔離は SKL-02 (サンドボックス) の担当であり、本器はその前段の
  一致率・重複・変異の検査に徹する。
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from ..contracts.types import canonical, sha256_hex


@dataclass
class ShadowCase:
    case_id: str
    input: Any
    expected: Any = None            # 既知の正解 (リプレイ台帳由来)。None なら基準関数と比較
    input_version: str = "v1"       # 入力の版。昇格には3版以上が必要
    has_expected: bool = False      # expected=None 自体が正解の場合に True


@dataclass
class CaseResult:
    case_id: str
    input_version: str
    matched: bool
    candidate_output: Any = None
    reference_output: Any = None
    error: str = ""                 # 候補 (または基準) の例外
    mutated_input: bool = False
    dangerous_effects: list = field(default_factory=list)
    duplicate_effect_keys: list = field(default_factory=list)


@dataclass
class ShadowReport:
    results: list = field(default_factory=list)   # list[CaseResult]
    gate_reasons: list = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def matched(self) -> int:
        return sum(1 for r in self.results if r.matched)

    @property
    def agreement_rate(self) -> float:
        return self.matched / self.total if self.total else 0.0

    @property
    def input_versions(self) -> set:
        return {r.input_version for r in self.results}

    @property
    def dangerous_duplicate_count(self) -> int:
        return sum(len(r.duplicate_effect_keys) for r in self.results)

    @property
    def dangerous_effect_count(self) -> int:
        return sum(len(r.dangerous_effects) for r in self.results)

    @property
    def mutation_count(self) -> int:
        return sum(1 for r in self.results if r.mutated_input)

    @property
    def error_count(self) -> int:
        return sum(1 for r in self.results if r.error)

    @property
    def promotion_allowed(self) -> bool:
        return not self.gate_reasons


def _fingerprint(obj: Any) -> str:
    try:
        return sha256_hex(canonical(obj))
    except (TypeError, ValueError):
        return sha256_hex(repr(obj).encode())


def _outputs_equal(a: Any, b: Any, tolerance: Optional[float]) -> bool:
    if tolerance is not None and isinstance(a, (int, float)) \
            and isinstance(b, (int, float)) \
            and not isinstance(a, bool) and not isinstance(b, bool):
        return math.isclose(a, b, rel_tol=0.0, abs_tol=tolerance)
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(
            _outputs_equal(a[k], b[k], tolerance) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(
            _outputs_equal(x, y, tolerance) for x, y in zip(a, b))
    return a == b


def _split_effects(output: Any):
    """候補出力が {"output": ..., "effects": [...]} 形式なら分離する。"""
    if isinstance(output, dict) and "effects" in output \
            and isinstance(output["effects"], list):
        return output.get("output"), output["effects"]
    return output, []


class ShadowEvaluator:
    """候補ロジックを基準 (既存ロジック or 既知の正解) と並走比較する。

    昇格ゲート (全て満たして初めて promotion_allowed):
    - ケース数が min_cases 以上
    - 入力版が min_input_versions (既定3) 種類以上
    - 一致率が min_agreement (既定100%)
    - 危険な効果 0、効果の冪等キー重複 0、入力変異 0、例外 0
    """

    def __init__(self, *, min_cases: int = 3, min_input_versions: int = 3,
                 min_agreement: float = 1.0,
                 dangerous_effect_types: Iterable[str] = (),
                 tolerance: Optional[float] = None,
                 comparator: Optional[Callable[[Any, Any], bool]] = None):
        if min_input_versions < 1:
            raise ValueError("min_input_versions は1以上")
        self.min_cases = min_cases
        self.min_input_versions = min_input_versions
        self.min_agreement = min_agreement
        self.dangerous_effect_types = set(dangerous_effect_types)
        self.tolerance = tolerance
        self.comparator = comparator

    def evaluate(self, candidate: Callable[[Any], Any],
                 cases: Iterable[ShadowCase],
                 baseline: Optional[Callable[[Any], Any]] = None
                 ) -> ShadowReport:
        """baseline があれば各ケースで基準出力を生成し、なければ
        case.expected (has_expected=True のもの) と比較する。"""
        report = ShadowReport()
        seen_effect_keys: dict = {}
        for case in cases:
            report.results.append(self._run_case(
                candidate, baseline, case, seen_effect_keys))
        report.gate_reasons = self._gate_reasons(report)
        return report

    def replay(self, candidate: Callable[[Any], Any],
               ledger_records: Iterable[dict]) -> ShadowReport:
        """過去台帳レコード {"case_id", "input", "expected",
        "input_version"} を決定論的に再実行して照合する。"""
        cases = []
        for i, rec in enumerate(ledger_records):
            if not isinstance(rec, dict) or "input" not in rec \
                    or "expected" not in rec:
                raise ValueError(f"リプレイ記録{i}に input/expected がない")
            cases.append(ShadowCase(
                case_id=str(rec.get("case_id", f"replay-{i}")),
                input=rec["input"], expected=rec["expected"],
                input_version=str(rec.get("input_version", "v1")),
                has_expected=True))
        return self.evaluate(candidate, cases)

    # ------------------------------------------------------------ 個別
    def _run_case(self, candidate, baseline, case, seen_effect_keys):
        result = CaseResult(case_id=case.case_id,
                            input_version=case.input_version, matched=False)
        pristine = _fingerprint(case.input)

        candidate_input = copy.deepcopy(case.input)
        try:
            raw_output = candidate(candidate_input)
        except Exception as exc:  # 候補の例外はケース失敗として記録し継続
            result.error = f"candidate: {type(exc).__name__}: {exc}"
            return result
        if _fingerprint(candidate_input) != pristine:
            result.mutated_input = True
        output, effects = _split_effects(raw_output)
        result.candidate_output = output

        for effect in effects:
            if not isinstance(effect, dict):
                result.dangerous_effects.append(repr(effect))
                continue
            if effect.get("type") in self.dangerous_effect_types:
                result.dangerous_effects.append(effect.get("type"))
            key = effect.get("idempotency_key") or effect.get("key")
            if key is not None:
                if key in seen_effect_keys:
                    result.duplicate_effect_keys.append(key)
                else:
                    seen_effect_keys[key] = case.case_id

        if baseline is not None:
            baseline_input = copy.deepcopy(case.input)
            try:
                reference = baseline(baseline_input)
            except Exception as exc:
                result.error = f"baseline: {type(exc).__name__}: {exc}"
                return result
            reference, _ = _split_effects(reference)
        elif case.has_expected:
            reference = case.expected
        else:
            result.error = "no reference: baseline も expected もない"
            return result
        result.reference_output = reference

        if self.comparator is not None:
            result.matched = bool(self.comparator(output, reference))
        else:
            result.matched = _outputs_equal(output, reference, self.tolerance)
        # 元入力が汚れていないことの最終確認 (深いコピーの保証)
        assert _fingerprint(case.input) == pristine
        return result

    def _gate_reasons(self, report: ShadowReport) -> list:
        reasons = []
        if report.total < self.min_cases:
            reasons.append(
                f"ケース不足: {report.total} < {self.min_cases}")
        if len(report.input_versions) < self.min_input_versions:
            reasons.append(
                f"入力版不足: {len(report.input_versions)}版 "
                f"< {self.min_input_versions}版 (3入力版以上で解禁)")
        if report.total and report.agreement_rate < self.min_agreement:
            reasons.append(
                f"一致率不足: {report.agreement_rate:.3f} "
                f"< {self.min_agreement:.3f}")
        if report.dangerous_effect_count:
            reasons.append(f"危険な効果あり: {report.dangerous_effect_count}件")
        if report.dangerous_duplicate_count:
            reasons.append(
                f"効果の重複あり: {report.dangerous_duplicate_count}件")
        if report.mutation_count:
            reasons.append(f"入力変異あり: {report.mutation_count}件")
        if report.error_count:
            reasons.append(f"例外あり: {report.error_count}件")
        return reasons
