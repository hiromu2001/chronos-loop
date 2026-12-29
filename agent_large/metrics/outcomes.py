"""INIT-11 夜間成果の算入判定（レビュー §15-3）。

算入条件（すべて満たすものだけ）:
- 就寝予定〜起床予定の間に検証完了 / ユーザーの介入0回 / 独立して利用可能
- 実体証拠あり / 同じ成果との重複なし
除外: 定期巡回・状態確認・再試行・同一成果を分割したファイル。
入力は注入式。実データ・実会話ログは読まない。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Iterable, Optional


class OutcomeKind(str, Enum):
    DELIVERABLE = "成果"
    PERIODIC_PATROL = "定期巡回"     # 除外
    STATUS_CHECK = "状態確認"       # 除外
    RETRY = "再試行"                # 除外
    SPLIT_FILE = "分割ファイル"      # 除外（同一成果の分割）


_EXCLUDED_KINDS = frozenset({
    OutcomeKind.PERIODIC_PATROL, OutcomeKind.STATUS_CHECK,
    OutcomeKind.RETRY, OutcomeKind.SPLIT_FILE,
})


@dataclass(frozen=True)
class Evidence:
    """実体証拠。path+sha256 が揃って初めて証拠ありとみなす。"""
    path: str
    sha256: str
    verified: bool = True

    @property
    def is_substantive(self) -> bool:
        return bool(self.path) and len(self.sha256) == 64 and self.verified is True


@dataclass(frozen=True)
class NightOutcome:
    outcome_id: str
    kind: OutcomeKind = OutcomeKind.DELIVERABLE
    verified_at: Optional[datetime] = None
    interventions: int = 0                 # ユーザーの介入回数
    independently_usable: bool = True
    evidence: Optional[Evidence] = None
    content_hash: Optional[str] = None     # 重複検出キー（なければ outcome_id）
    group_id: Optional[str] = None         # 同一成果の分割を束ねるキー
    presented_at: Optional[datetime] = None
    adopted: Optional[bool] = None         # None=未判定
    adoption_evidence: bool = False        # 採用/実利用の証拠


@dataclass(frozen=True)
class OutcomeVerdict:
    outcome_id: str
    counted: bool
    exclusion_reasons: tuple[str, ...] = ()


def evaluate_outcomes(
    outcomes: Iterable[NightOutcome],
    sleep_start: datetime,
    wake_at: datetime,
) -> list[OutcomeVerdict]:
    """1晩分の成果候補を判定する。重複・分割は先に出た1件だけ算入候補。"""
    seen_hashes: set[str] = set()
    seen_groups: set[str] = set()
    verdicts: list[OutcomeVerdict] = []
    for o in outcomes:
        reasons: list[str] = []
        if o.kind in _EXCLUDED_KINDS:
            reasons.append(f"除外種別:{o.kind.value}")
        if o.verified_at is None:
            reasons.append("検証完了時刻なし")
        elif not (sleep_start <= o.verified_at < wake_at):
            reasons.append("睡眠区間外の検証完了")
        if type(o.interventions) is not int or o.interventions != 0:
            reasons.append(f"ユーザー介入{o.interventions}回")
        if o.independently_usable is not True:
            reasons.append("独立利用不可")
        if o.evidence is None or not o.evidence.is_substantive:
            reasons.append("実体証拠なし")
        key = o.content_hash or o.outcome_id
        if key in seen_hashes:
            reasons.append("重複成果")
        if o.group_id is not None and o.group_id in seen_groups:
            reasons.append("同一成果の分割")
        # 重複キーは算入可否によらず登録し、後続の同一物を必ず弾く。
        seen_hashes.add(key)
        if o.group_id is not None:
            seen_groups.add(o.group_id)
        verdicts.append(OutcomeVerdict(o.outcome_id, not reasons, tuple(reasons)))
    return verdicts


def counted_ids(verdicts: Iterable[OutcomeVerdict]) -> list[str]:
    return [v.outcome_id for v in verdicts if v.counted]
