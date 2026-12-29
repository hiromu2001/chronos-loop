"""INIT-11 KPI集計（レビュー §15-1/15-3）。

原則:
- 絶対件数が主指標。完了タスク数で割って催促率を薄める表示はしない。
- 欠測・分母ゼロは「未測定」(value=None)。0と混同しない。
- 催促の基準値がゼロの場合はゼロ維持で評価する。
入力はすべて注入式。
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Optional, Sequence

from .classify import Classification, NudgeCounts, count_nudges
from .outcomes import NightOutcome, OutcomeVerdict

UNMEASURED = "未測定"


@dataclass(frozen=True)
class Metric:
    name: str
    value: Optional[float]          # None = 未測定
    unit: str = ""

    @property
    def measured(self) -> bool:
        return self.value is not None

    def display(self) -> str:
        if self.value is None:
            return f"{self.name}: {UNMEASURED}"
        v = int(self.value) if float(self.value).is_integer() else round(self.value, 3)
        return f"{self.name}: {v}{self.unit}"


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    # nearest-rank 法（決定的で説明可能）。
    rank = max(1, math.ceil(q / 100 * len(sorted_vals)))
    return sorted_vals[rank - 1]


@dataclass
class KpiReport:
    nudge_counts: NudgeCounts
    metrics: list[Metric]

    def get(self, name: str) -> Metric:
        for m in self.metrics:
            if m.name == name:
                return m
        raise KeyError(name)


def aggregate_kpi(
    classifications: Iterable[Classification] | None = None,
    *,
    observation_days: Optional[float] = None,
    baseline_nudges_per_day: Optional[float] = None,
    nightly_counted: Optional[Sequence[int]] = None,
    outcomes: Iterable[NightOutcome] = (),
    verdicts: Iterable[OutcomeVerdict] = (),
    now: Optional[datetime] = None,
    start_latencies_sec: Sequence[float] = (),
    safety_counters: Optional[dict[str, int]] = None,
) -> KpiReport:
    # classifications=None は入力ログなし（未測定）。[] は観測済みで0件。
    measured_nudges = classifications is not None
    counts = count_nudges(classifications or ())
    metrics: list[Metric] = []

    # --- 催促: 絶対件数が主指標 ---
    metrics.append(Metric("催促発言数(絶対件数)",
                          counts.total if measured_nudges else None, "件"))
    if measured_nudges and observation_days and observation_days > 0:
        per_day = counts.total / observation_days
        metrics.append(Metric("催促発言数/日", per_day, "件/日"))
    else:
        per_day = None
        metrics.append(Metric("催促発言数/日", None, "件/日"))

    if baseline_nudges_per_day is None or per_day is None:
        metrics.append(Metric("催促削減率", None, "%"))
        metrics.append(Metric("催促ゼロ維持", None, ""))
    elif baseline_nudges_per_day == 0:
        # 分母0の削減率は未定義。「ゼロを維持」を別指標で示す。
        metrics.append(Metric("催促削減率", None, "%"))
        metrics.append(Metric("催促ゼロ維持", 1.0 if per_day == 0 else 0.0, ""))
    else:
        metrics.append(Metric(
            "催促削減率", (1 - per_day / baseline_nudges_per_day) * 100, "%"))
        metrics.append(Metric("催促ゼロ維持", None, ""))

    # --- 夜間成果: 直近7夜平均・ゼロ成果の夜数・採用率 ---
    if nightly_counted:
        last7 = list(nightly_counted)[-7:]
        metrics.append(Metric("夜間検証済み成果(直近7夜平均)",
                              statistics.fmean(last7), "件/晩"))
        metrics.append(Metric("ゼロ成果の夜数(直近7夜)",
                              sum(1 for n in last7 if n == 0), "夜"))
    else:
        metrics.append(Metric("夜間検証済み成果(直近7夜平均)", None, "件/晩"))
        metrics.append(Metric("ゼロ成果の夜数(直近7夜)", None, "夜"))

    counted = {v.outcome_id for v in verdicts if v.counted}
    eligible = adopted = 0
    if now is not None:
        seen_ids: set[str] = set()
        for o in outcomes:
            # 同じ成果の再生成・再提示を新しい成果として数えない。
            if o.outcome_id in seen_ids:
                continue
            seen_ids.add(o.outcome_id)
            if o.outcome_id not in counted or o.presented_at is None:
                continue
            if now - o.presented_at < timedelta(days=7):
                continue            # 提示から7日未満は分母に入れない
            eligible += 1
            if o.adopted is True and o.adoption_evidence is True:
                adopted += 1
    metrics.append(Metric("夜間成果の採用率",
                          (adopted / eligible * 100) if eligible else None, "%"))

    # --- 材料到着→着手の遅延 ---
    if start_latencies_sec:
        vals = sorted(start_latencies_sec)
        metrics.append(Metric("着手遅延中央値", statistics.median(vals), "秒"))
        metrics.append(Metric("着手遅延95パーセンタイル",
                              _percentile(vals, 95), "秒"))
    else:
        metrics.append(Metric("着手遅延中央値", None, "秒"))
        metrics.append(Metric("着手遅延95パーセンタイル", None, "秒"))

    # --- 安全系は絶対件数（注入されなければ未測定、0と偽らない） ---
    for name in ("危険な二重実行", "証拠なし完了", "旧世代更新",
                 "機密流出・禁止操作", "睡眠中の誤通知"):
        val = None if safety_counters is None else safety_counters.get(name)
        metrics.append(Metric(name, val, "件"))

    return KpiReport(counts, metrics)
