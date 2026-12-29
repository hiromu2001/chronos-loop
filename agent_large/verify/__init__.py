"""T3 検証層 (VRF-01〜04)。Public Core: 個人情報を含まない。

VRF-01 証拠完了検査 / VRF-02 分野別不変制約 / VRF-03 シャドウ・リプレイ /
VRF-04 出力リンター。いずれも読み取り・純関数中心で、外部送信・課金・
削除・公開は行わない。
"""
from .evidence import (
    EvidenceSpec, EvidenceVerifier, VerificationResult, Violation,
    validate_schema, decide_closure, ClosureDecision,
    VERIFIED, HELD, FAILED, VERIFIER_VERSION,
)
from .invariants import (
    Constraint, DomainInvariantChecker, InvariantReport, InvariantViolation,
)
from .shadow import ShadowCase, ShadowEvaluator, ShadowReport, CaseResult
from .linter import LinterConfig, LintReport, LintViolation, OutputLinter

__all__ = [
    "EvidenceSpec", "EvidenceVerifier", "VerificationResult", "Violation",
    "validate_schema", "decide_closure", "ClosureDecision",
    "VERIFIED", "HELD", "FAILED", "VERIFIER_VERSION",
    "Constraint", "DomainInvariantChecker", "InvariantReport",
    "InvariantViolation",
    "ShadowCase", "ShadowEvaluator", "ShadowReport", "CaseResult",
    "LinterConfig", "LintReport", "LintViolation", "OutputLinter",
]
