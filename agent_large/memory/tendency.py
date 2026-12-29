"""MEM-02 Preference & Judgment Learner.

Learns decision tendencies from adoption/rejection history. Review fix G
(anti-sycophancy): a recommendation that merely mirrors the learned
preference is not allowed out the door -- every recommendation must carry
at least one counter-argument (反対根拠), and the share of recommendations
aligned with the learned preference is tracked as a monitoring metric.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field


class RecommendationRejected(Exception):
    """Raised when a recommendation lacks counter-evidence (fix G)."""


@dataclass
class DecisionRecord:
    dimension: str            # e.g. "scope", "waiting", "display", "study_style"
    chosen: str               # chosen value/tag
    rejected: tuple = ()      # rejected values/tags
    reason: str = ""
    evidence_id: str = ""     # pointer id into episodic layer
    ts: float = field(default_factory=time.time)
    record_id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass
class TendencyEntry:
    dimension: str
    value: str
    wins: int = 0
    losses: int = 0
    evidence_ids: list = field(default_factory=list)

    @property
    def support(self) -> int:
        return self.wins + self.losses

    @property
    def confidence(self) -> float:
        # Laplace-smoothed win rate; 0.5 = no information.
        return (self.wins + 1) / (self.support + 2)


@dataclass
class Recommendation:
    dimension: str
    recommended: str
    alternatives: tuple
    counter_arguments: tuple          # mandatory, >=1 (fix G)
    supporting_evidence_ids: tuple = ()
    tendency_confidence: float = 0.5
    aligned_with_preference: bool = False


class JudgmentLearner:
    def __init__(self):
        self._decisions: list[DecisionRecord] = []
        self._profile: dict[tuple, TendencyEntry] = {}
        self._recommendations: list[Recommendation] = []

    def record_decision(self, dimension: str, chosen: str, rejected=(),
                        reason: str = "", evidence_id: str = "") -> DecisionRecord:
        if not dimension or not chosen:
            raise ValueError("dimension and chosen are required")
        if chosen in rejected:
            raise ValueError("chosen cannot also be rejected")
        rec = DecisionRecord(dimension, chosen, tuple(rejected), reason, evidence_id)
        self._decisions.append(rec)
        win = self._entry(dimension, chosen)
        win.wins += 1
        if evidence_id:
            win.evidence_ids.append(evidence_id)
        for value in rejected:
            lose = self._entry(dimension, value)
            lose.losses += 1
            if evidence_id:
                lose.evidence_ids.append(evidence_id)
        return rec

    def _entry(self, dimension, value) -> TendencyEntry:
        key = (dimension, value)
        if key not in self._profile:
            self._profile[key] = TendencyEntry(dimension, value)
        return self._profile[key]

    def profile(self, dimension: str | None = None) -> list[dict]:
        rows = [e for e in self._profile.values()
                if dimension is None or e.dimension == dimension]
        rows.sort(key=lambda e: (e.dimension, -e.confidence, e.value))
        return [{"dimension": e.dimension, "value": e.value,
                 "wins": e.wins, "losses": e.losses, "support": e.support,
                 "confidence": round(e.confidence, 4),
                 "evidence_ids": list(e.evidence_ids)} for e in rows]

    def preferred(self, dimension: str) -> TendencyEntry | None:
        rows = [e for e in self._profile.values() if e.dimension == dimension]
        if not rows:
            return None
        return max(rows, key=lambda e: (e.confidence, e.support))

    def score_option(self, dimension: str, value: str) -> float:
        e = self._profile.get((dimension, value))
        return e.confidence if e else 0.5

    def recommend(self, dimension: str, options, counter_arguments,
                  supporting_evidence_ids=()) -> Recommendation:
        """Pick the tendency-best option, but refuse to emit it without
        counter-evidence (Review fix G)."""
        options = tuple(options)
        if len(options) < 2:
            raise RecommendationRejected("need at least 2 options to recommend")
        counters = tuple(c for c in (counter_arguments or ()) if c and c.strip())
        if not counters:
            raise RecommendationRejected(
                "counter_arguments required: a recommendation without "
                "opposing evidence is sycophancy-prone (fix G)")
        best = max(options, key=lambda v: self.score_option(dimension, v))
        pref = self.preferred(dimension)
        entry = self._profile.get((dimension, best))
        rec = Recommendation(
            dimension=dimension, recommended=best,
            alternatives=tuple(o for o in options if o != best),
            counter_arguments=counters,
            supporting_evidence_ids=tuple(
                supporting_evidence_ids
                or (entry.evidence_ids if entry else ())),
            tendency_confidence=round(self.score_option(dimension, best), 4),
            aligned_with_preference=bool(pref and pref.value == best))
        self._recommendations.append(rec)
        return rec

    def sycophancy_metrics(self) -> dict:
        """Monitoring metric from fix G / Review table I."""
        total = len(self._recommendations)
        with_counter = sum(1 for r in self._recommendations if r.counter_arguments)
        aligned = sum(1 for r in self._recommendations if r.aligned_with_preference)
        return {
            "recommendations": total,
            "with_counter_argument_ratio": (with_counter / total) if total else 1.0,
            "aligned_with_preference_ratio": (aligned / total) if total else 0.0,
        }
