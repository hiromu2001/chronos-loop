"""MEM-03 Failure Root-Cause & Capability Explorer.

Every failure gets a cause_key; repeated same-cause failures escalate the
assignee tier (3 strikes), and each failure yields a one-factor-at-a-time
isolation experiment task so the capability frontier is measured, not guessed.
"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field

CAUSE_KEYS = ("limit", "data", "hypothesis", "environment", "model_limit", "unknown")

# Ordered: first match wins. Patterns are generic engineering signals.
_RULES = [
    ("limit", r"429|rate.?limit|quota|上限|リセット|too many requests|capacity"),
    ("data", r"missing|not found|no such|empty|schema|parse|format|欠損|形式|データ"),
    ("environment", r"timeout|connection|network|permission denied|disk|oom|"
                    r"out of memory|環境|接続|権限"),
    ("model_limit", r"syntax|崩れ|hallucinat|context length|truncat|モデル限界"),
    ("hypothesis", r"assumption|hypothesis|仮説|前提|expected .* got|mismatch|不一致"),
]
_COMPILED = [(k, re.compile(p, re.IGNORECASE)) for k, p in _RULES]

ESCALATION_THRESHOLD = 3
TIERS = ("standard", "senior", "top")   # assignee upgrade ladder


def classify_cause(message: str, explicit: str | None = None) -> str:
    if explicit is not None:
        if explicit not in CAUSE_KEYS:
            raise ValueError(f"unknown cause_key: {explicit}")
        return explicit
    text = message or ""
    for key, pat in _COMPILED:
        if pat.search(text):
            return key
    return "unknown"


@dataclass
class FailureRecord:
    component: str
    message: str
    cause_key: str
    method: str = ""        # model / method identifier (generic label)
    task_type: str = ""
    evidence_id: str = ""
    ts: float = field(default_factory=time.time)
    record_id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass
class IsolationExperiment:
    """One-factor isolation task, injectable into a task DAG."""
    title: str
    cause_key: str
    vary_one_factor: str
    hold_constant: tuple
    discriminating_outcome: str
    depends_on: tuple = ()
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex)


_ISOLATION = {
    "limit": ("quota window / request rate",
              "same payload succeeds after reset or at lower rate"),
    "data": ("input record set (known-good fixture vs failing input)",
             "fixture passes and failing input reproduces -> data cause"),
    "hypothesis": ("the single assumption under test",
                   "flipping only that assumption flips the outcome"),
    "environment": ("execution environment (fresh sandbox vs current)",
                    "fresh environment passes -> environment cause"),
    "model_limit": ("task size / structure complexity, halved",
                    "halved task passes, full task fails -> capability boundary"),
    "unknown": ("reproduction input, minimised",
                "minimal repro isolates the failing factor"),
}


class FailureExplorer:
    def __init__(self):
        self._failures: list[FailureRecord] = []
        self._outcomes: dict[tuple, dict] = {}   # (method, task_type) -> counts

    def record_failure(self, component: str, message: str,
                       cause_key: str | None = None, method: str = "",
                       task_type: str = "", evidence_id: str = "") -> FailureRecord:
        rec = FailureRecord(component, message,
                            classify_cause(message, cause_key),
                            method, task_type, evidence_id)
        self._failures.append(rec)
        if method:
            self._bump(method, task_type, ok=False)
        return rec

    def record_success(self, method: str, task_type: str = "") -> None:
        self._bump(method, task_type, ok=True)

    def _bump(self, method, task_type, ok):
        row = self._outcomes.setdefault((method, task_type),
                                        {"success": 0, "failure": 0})
        row["success" if ok else "failure"] += 1

    def cause_count(self, component: str, cause_key: str) -> int:
        return sum(1 for f in self._failures
                   if f.component == component and f.cause_key == cause_key)

    def escalation(self, component: str, cause_key: str) -> dict:
        """Same cause 3x -> upgrade assignee tier (never just retry)."""
        n = self.cause_count(component, cause_key)
        level = min(n // ESCALATION_THRESHOLD, len(TIERS) - 1)
        return {"component": component, "cause_key": cause_key, "count": n,
                "escalated": n >= ESCALATION_THRESHOLD,
                "assignee_tier": TIERS[level], "level": level}

    def isolation_experiment(self, failure: FailureRecord,
                             depends_on=()) -> IsolationExperiment:
        factor, outcome = _ISOLATION[failure.cause_key]
        return IsolationExperiment(
            title=f"isolate {failure.cause_key} in {failure.component}",
            cause_key=failure.cause_key,
            vary_one_factor=factor,
            hold_constant=("code version", "seed", "all other inputs"),
            discriminating_outcome=outcome,
            depends_on=tuple(depends_on))

    def capability_map(self) -> list[dict]:
        rows = []
        for (method, task_type), c in sorted(self._outcomes.items()):
            total = c["success"] + c["failure"]
            rows.append({"method": method, "task_type": task_type,
                         "success": c["success"], "failure": c["failure"],
                         "success_rate": round(c["success"] / total, 4) if total else 0.0})
        return rows

    def failures(self) -> list[FailureRecord]:
        return list(self._failures)
