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
from datetime import date, datetime, timedelta
from typing import Iterable, Mapping, Optional, Sequence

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


def _iso_date(value, name: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{name} は YYYY-MM-DD 形式の文字列: {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} は YYYY-MM-DD 形式: {value!r}") from exc


def _non_negative(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} は0以上の有限数: {value!r}")
    return float(value)


def _non_negative_int(value, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} は0以上の整数: {value!r}")
    return value


def _validate_count_sequence(values, name: str) -> list[int]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{name} は配列でなければならない: {values!r}")
    return [_non_negative_int(v, name) for v in values]


def _validate_seconds_sequence(values, name: str) -> list[float]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{name} は配列でなければならない: {values!r}")
    return [_non_negative(v, name) for v in values]


def _validate_safety_counters(counters) -> dict[str, int | None]:
    if not isinstance(counters, Mapping):
        raise ValueError(
            f"safety_counters は辞書でなければならない: {counters!r}")
    out: dict[str, int | None] = {}
    for key, val in counters.items():
        if not isinstance(key, str):
            raise ValueError(f"safety_counters のキーは文字列: {key!r}")
        out[key] = None if val is None else _non_negative_int(
            val, f"safety_counters[{key!r}]")
    return out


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
    user_work_minutes: Optional[Mapping[str, float]] = None,
    observed_dates: Optional[Iterable[str]] = None,
    window: Optional[Sequence[str]] = None,
    oversights: Optional[int] = None,
) -> KpiReport:
    # classifications=None は入力ログなし（未測定）。[] は観測済みで0件。
    measured_nudges = classifications is not None
    counts = count_nudges(classifications or ())
    metrics: list[Metric] = []

    # --- 催促: 絶対件数が主指標 ---
    if observation_days is not None:
        observation_days = _non_negative(observation_days, "observation_days")
    if baseline_nudges_per_day is not None:
        baseline_nudges_per_day = _non_negative(
            baseline_nudges_per_day, "baseline_nudges_per_day")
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
    if nightly_counted is not None:
        nightly_counted = _validate_count_sequence(
            nightly_counted, "nightly_counted")
    if nightly_counted:
        last7 = list(nightly_counted)[-7:]
        metrics.append(Metric("夜間検証済み成果(直近7夜平均)",
                              statistics.fmean(last7), "件/晩"))
        metrics.append(Metric("ゼロ成果の夜数(直近7夜)",
                              sum(1 for n in last7 if n == 0), "夜"))
    else:
        metrics.append(Metric("夜間検証済み成果(直近7夜平均)", None, "件/晩"))
        metrics.append(Metric("ゼロ成果の夜数(直近7夜)", None, "夜"))

    # R13: 同一成果に矛盾した重複判定 (counted=True と False) があれば拒否する。
    verdict_by_id: dict[str, bool] = {}
    for v in verdicts:
        oid = v.outcome_id
        flag = bool(v.counted)
        if oid in verdict_by_id and verdict_by_id[oid] != flag:
            raise ValueError(f"矛盾した重複判定を検出: outcome_id={oid!r}")
        verdict_by_id[oid] = flag
    counted = {oid for oid, flag in verdict_by_id.items() if flag}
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
    validated_latencies = _validate_seconds_sequence(
        start_latencies_sec, "start_latencies_sec")
    if validated_latencies:
        vals = sorted(validated_latencies)
        metrics.append(Metric("着手遅延中央値", statistics.median(vals), "秒"))
        metrics.append(Metric("着手遅延95パーセンタイル",
                              _percentile(vals, 95), "秒"))
    else:
        metrics.append(Metric("着手遅延中央値", None, "秒"))
        metrics.append(Metric("着手遅延95パーセンタイル", None, "秒"))

    # --- 安全系は絶対件数（注入されなければ未測定、0と偽らない） ---
    validated_safety = (
        None if safety_counters is None
        else _validate_safety_counters(safety_counters))
    for name in ("危険な二重実行", "証拠なし完了", "旧世代更新",
                 "機密流出・禁止操作", "睡眠中の誤通知"):
        val = None if validated_safety is None else validated_safety.get(name)
        metrics.append(Metric(name, val, "件"))

    # --- 採用成果の絶対件数 (率だけでなく件数でも見る) ---
    if now is not None and (eligible or adopted):
        metrics.append(Metric("採用成果数", float(adopted), "件"))
        metrics.append(Metric("採用判定対象数", float(eligible), "件"))
    else:
        metrics.append(Metric("採用成果数", None, "件"))
        metrics.append(Metric("採用判定対象数", None, "件"))

    # --- 本人の作業時間: 日付→分。未入力は未測定で、0分と偽らない ---
    if user_work_minutes:
        days = {_iso_date(k, "user_work_minutes の日付"):
                _non_negative(v, "user_work_minutes の値")
                for k, v in user_work_minutes.items()}
        total = sum(days.values())
        metrics.append(Metric("本人の作業時間(合計)", total, "分"))
        metrics.append(Metric("本人の作業時間(記録日平均)",
                              total / len(days), "分/日"))
    else:
        metrics.append(Metric("本人の作業時間(合計)", None, "分"))
        metrics.append(Metric("本人の作業時間(記録日平均)", None, "分/日"))

    # --- 観測日数と未観測日数: 窓と観測日の両方がある時だけ ---
    if window is not None and observed_dates is not None:
        if len(window) != 2:
            raise ValueError("window は [開始日, 終了日] の2要素")
        start, end = _iso_date(window[0], "window[0]"), _iso_date(window[1], "window[1]")
        if end < start:
            raise ValueError("window の終了日が開始日より前です")
        span = (end - start).days + 1
        seen = {d for d in (_iso_date(x, "observed_dates の日付")
                            for x in observed_dates) if start <= d <= end}
        metrics.append(Metric("観測日数", float(len(seen)), "日"))
        metrics.append(Metric("未観測日数", float(span - len(seen)), "日"))
    else:
        metrics.append(Metric("観測日数", None, "日"))
        metrics.append(Metric("未観測日数", None, "日"))

    # --- 見落とし: 本人が気づいた見落としの件数。未入力は未測定 ---
    if oversights is None:
        metrics.append(Metric("見落とし件数", None, "件"))
    else:
        metrics.append(Metric("見落とし件数",
                              _non_negative_int(oversights, "oversights"), "件"))

    return KpiReport(counts, metrics)
