"""DOM-01 共通インターフェース (Public Core)。

分野アダプタは入力を注入されるだけであり、外部ツール接続・実データ読取・
外部効果を一切行わない。固有名詞・個人数値・実対象名はコードに置かず、
Private Overlay 側が ``config`` として注入する。

共通契約:
  1. 観測イベント正規化  : ``normalize(raw) -> Observation``
  2. アクション提案      : ``propose(obs) -> list[ActionProposal]`` (優先度降順)
  3. 証拠形式            : ``evidence_for(proposal, result) -> Evidence``
  4. 分野別不変制約フック: ``check_invariants(obs, proposal=None) -> list[str]``
  5. ゲート要否判定      : ``gate_for(action, payload=None) -> GateResult``
"""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from ..safety.gate import (CROSSING_ACTIONS as _GATE_CROSSING_ACTIONS,
                           FORBIDDEN_DATA_CLASSES as _GATE_FORBIDDEN_DATA_CLASSES,
                           GateConfig, classify, is_forbidden_class)
from ..contracts.types import (
    GATE_ALLOW,
    GATE_DENY,
    GATE_HOLD,
    Evidence,
    GateResult,
    canonical,
    sha256_hex,
)

# 越境カテゴリ・持ち出し禁止データ分類は中央ゲート(safety.gate)が唯一の正本。
# 分野側で追加できる(extra_crossing_actions)が外せない。
CROSSING_ACTIONS = _GATE_CROSSING_ACTIONS
FORBIDDEN_DATA_CLASSES = _GATE_FORBIDDEN_DATA_CLASSES
# 観測入力に現れたら正規化を拒否するキー (再帰検査、大小文字・区切り正規化後)。
FORBIDDEN_KEYS = frozenset({
    "sensitive", "sensitiverow", "restricteddata", "individualprediction",
    "credential", "credentials", "password", "secret", "apikey",
    "accesstoken", "refreshtoken", "privatekey",
})


def _norm_key(key: Any) -> str:
    return "".join(ch for ch in str(key).lower() if ch.isalnum())


def find_forbidden_keys(obj: Any, _path: str = "") -> list[str]:
    """禁止キーの出現パスを再帰的に集める。値は読まない・返さない。"""
    hits: list[str] = []
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            p = f"{_path}.{k}" if _path else str(k)
            if _norm_key(k) in FORBIDDEN_KEYS:
                hits.append(p)
            hits.extend(find_forbidden_keys(v, p))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            hits.extend(find_forbidden_keys(v, f"{_path}[{i}]"))
    return hits


def is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def require_number(raw: Mapping[str, Any], key: str, *, required: bool = False,
                   minimum: float | None = None, maximum: float | None = None) -> float | None:
    if key not in raw or raw[key] is None:
        if required:
            raise ValueError(f"missing required metric: {key}")
        return None
    v = raw[key]
    if not is_number(v):
        raise ValueError(f"metric must be a finite number: {key}")
    v = float(v)
    if minimum is not None and v < minimum:
        raise ValueError(f"metric below minimum: {key}")
    if maximum is not None and v > maximum:
        raise ValueError(f"metric above maximum: {key}")
    return v


def require_bool(raw: Mapping[str, Any], key: str, *,
                 default: bool | None = None) -> bool | None:
    """真偽値は type(value) is bool のときだけ受け付ける。

    "false" のような文字列・数値・欠測を肯定扱いしない。欠測/None は
    default（既定 None=不明）を返し、許可条件を成立させない。
    """
    if key not in raw or raw[key] is None:
        return default
    v = raw[key]
    if type(v) is not bool:
        raise ValueError(f"metric must be a boolean: {key}")
    return v


def require_count(raw: Mapping[str, Any], key: str, *,
                  required: bool = False, minimum: int = 0) -> float | None:
    """件数は負数・小数・真偽値・非有限値を拒否する。欠測は None。"""
    v = require_number(raw, key, required=required, minimum=minimum)
    if v is None:
        return None
    if not float(v).is_integer():
        raise ValueError(f"metric must be an integer count: {key}")
    return v


@dataclass(frozen=True)
class Observation:
    """正規化済み観測。metrics は数値のみ、fields は分野固有の構造化入力。"""
    domain: str
    kind: str
    ts: float
    metrics: Mapping[str, float] = field(default_factory=dict)
    fields: Mapping[str, Any] = field(default_factory=dict)
    tags: tuple[str, ...] = ()

    def metric(self, key: str, default: float | None = None) -> float | None:
        v = self.metrics.get(key, default)
        return None if v is None else float(v)


@dataclass(frozen=True)
class ActionProposal:
    domain: str
    action: str
    rationale: str
    priority: float  # 0..100
    gate: GateResult
    payload: Mapping[str, Any] = field(default_factory=dict)
    evidence_required: tuple[str, ...] = ("result_record",)

    @property
    def requires_gate(self) -> bool:
        return self.gate.decision != GATE_ALLOW

    @property
    def dedupe_key(self) -> str:
        body = {"domain": self.domain, "action": self.action,
                "payload": dict(self.payload)}
        return sha256_hex(canonical(body))[:16]


# ---------------------------------------------------------------- 純粋計算

def deadline_plan(now_ts: float, deadline_ts: float, remaining_units: float,
                  capacity_per_day: float | None = None) -> dict[str, Any]:
    """締切逆算: 残日数・必要ペース・余裕・緊急度。"""
    if not all(is_number(x) for x in (now_ts, deadline_ts, remaining_units)):
        raise ValueError("deadline_plan inputs must be finite numbers")
    if remaining_units < 0:
        raise ValueError("remaining_units must be >= 0")
    days_left = (deadline_ts - now_ts) / 86400.0
    overdue = days_left < 0
    required_per_day = None
    if remaining_units == 0:
        required_per_day = 0.0
    elif days_left > 0:
        required_per_day = remaining_units / days_left
    slack_days = None
    feasible = None
    if capacity_per_day is not None:
        if not is_number(capacity_per_day) or capacity_per_day <= 0:
            raise ValueError("capacity_per_day must be > 0")
        need_days = remaining_units / capacity_per_day if remaining_units else 0.0
        slack_days = days_left - need_days
        feasible = slack_days >= 0
    if remaining_units == 0:
        urgency = 0.0
    elif overdue:
        urgency = 100.0
    elif days_left <= 1:
        urgency = 90.0
    elif days_left <= 3:
        urgency = 75.0
    elif days_left <= 7:
        urgency = 55.0
    elif days_left <= 30:
        urgency = 30.0
    else:
        urgency = 10.0
    if feasible is False:
        urgency = max(urgency, 85.0)
    return {"days_left": days_left, "overdue": overdue,
            "required_per_day": required_per_day, "slack_days": slack_days,
            "feasible": feasible, "urgency": urgency}


def progress_drift(planned: float, actual: float, tolerance: float = 0.05) -> dict[str, Any]:
    """進捗ズレ検出。planned=0 のときは比率を定義しない。"""
    if not all(is_number(x) for x in (planned, actual, tolerance)):
        raise ValueError("progress_drift inputs must be finite numbers")
    if planned < 0 or actual < 0 or tolerance < 0:
        raise ValueError("progress_drift inputs must be >= 0")
    if planned == 0:
        return {"ratio": None, "drift": actual, "status": "ahead" if actual > 0 else "on_track"}
    ratio = actual / planned
    drift = actual - planned
    if ratio < 1.0 - tolerance:
        status = "behind"
    elif ratio > 1.0 + tolerance:
        status = "ahead"
    else:
        status = "on_track"
    return {"ratio": ratio, "drift": drift, "status": status}


def floor_guard(value: float, floor: float | None = None,
                ceiling: float | None = None) -> dict[str, Any]:
    """下限/上限ガード。提案値が下限を割る場合は引き上げた値を返す。"""
    if not is_number(value):
        raise ValueError("value must be a finite number")
    for bound in (floor, ceiling):
        if bound is not None and not is_number(bound):
            raise ValueError("bounds must be finite numbers")
    if floor is not None and ceiling is not None and floor > ceiling:
        raise ValueError("floor must be <= ceiling")
    guarded = value
    if floor is not None:
        guarded = max(guarded, floor)
    if ceiling is not None:
        guarded = min(guarded, ceiling)
    return {"value": value, "guarded": guarded,
            "below_floor": floor is not None and value < floor,
            "above_ceiling": ceiling is not None and value > ceiling,
            "shortfall": (floor - value) if floor is not None and value < floor else 0.0}


def free_slots(busy: Sequence[Sequence[float]], window: Sequence[float],
               min_minutes: float = 0.0) -> list[tuple[float, float]]:
    """空き時間算出: busy 区間を統合し window 内の空き (epoch秒) を返す。"""
    if len(window) != 2 or not all(is_number(x) for x in window) or window[0] >= window[1]:
        raise ValueError("window must be [start, end] with start < end")
    clipped: list[tuple[float, float]] = []
    for iv in busy:
        if len(iv) != 2 or not all(is_number(x) for x in iv) or iv[0] > iv[1]:
            raise ValueError("busy intervals must be [start, end] with start <= end")
        s, e = max(float(iv[0]), float(window[0])), min(float(iv[1]), float(window[1]))
        if s < e:
            clipped.append((s, e))
    clipped.sort()
    merged: list[list[float]] = []
    for s, e in clipped:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    slots: list[tuple[float, float]] = []
    cursor = float(window[0])
    for s, e in merged:
        if cursor < s:
            slots.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < float(window[1]):
        slots.append((cursor, float(window[1])))
    return [(s, e) for s, e in slots if (e - s) / 60.0 >= min_minutes]


def overlapping_pairs(busy: Sequence[Sequence[float]]) -> list[tuple[int, int]]:
    pairs = []
    ivs = [(float(a), float(b)) for a, b in busy]
    for i in range(len(ivs)):
        for j in range(i + 1, len(ivs)):
            if ivs[i][0] < ivs[j][1] and ivs[j][0] < ivs[i][1]:
                pairs.append((i, j))
    return pairs


def backlog_priority(impact: float, effort: float, urgency: float = 0.0,
                     risk: float = 0.0) -> float:
    """バックログ優先度 0..100。impact/urgency/risk は 0..10、effort は >0。"""
    if not all(is_number(x) for x in (impact, effort, urgency, risk)):
        raise ValueError("backlog inputs must be finite numbers")
    if effort <= 0:
        raise ValueError("effort must be > 0")
    for v in (impact, urgency, risk):
        if not 0 <= v <= 10:
            raise ValueError("impact/urgency/risk must be within 0..10")
    score = (impact * 6.0 + urgency * 3.0 + (10.0 - risk) * 1.0) / (1.0 + math.log1p(effort))
    return max(0.0, min(100.0, score))


def total_cost(base: float, fees: Iterable[float] = ()) -> float:
    """実質総額 = 本体 + 全手数料。負の金額は拒否する。"""
    if not is_number(base) or base < 0:
        raise ValueError("base must be a finite number >= 0")
    total = float(base)
    for f in fees:
        if not is_number(f) or f < 0:
            raise ValueError("fees must be finite numbers >= 0")
        total += float(f)
    return total


def goal_gap(current: Mapping[str, float], target: Mapping[str, float],
             factors: Mapping[str, float] | None = None) -> list[dict[str, Any]]:
    """目標差分マッピング: 不足が大きい順 (重み付き) に並べる。"""
    factors = factors or {}
    rows = []
    for key, tgt in target.items():
        cur = current.get(key, 0.0)
        if not is_number(cur) or not is_number(tgt):
            raise ValueError("goal values must be finite numbers")
        w = factors.get(key, 1.0)
        if not is_number(w) or w < 0:
            raise ValueError("factors must be finite numbers >= 0")
        gap = max(0.0, float(tgt) - float(cur))
        rows.append({"key": str(key), "current": float(cur), "target": float(tgt),
                     "gap": gap, "factored_gap": gap * float(w),
                     "ratio": (float(cur) / float(tgt)) if tgt else None})
    rows.sort(key=lambda r: (-r["factored_gap"], r["key"]))
    return rows


# ---------------------------------------------------------------- 基底

class DomainAdapter(ABC):
    """7分野共通インターフェース。サブクラスは分野固有ロジックだけ書く。"""

    domain_id: str = ""
    extra_crossing_actions: frozenset[str] = frozenset()

    def __init__(self, config: Mapping[str, Any] | None = None):
        # 設定は注入のみ。コピーして外部からの後変更を遮断する。
        self.config: dict[str, Any] = dict(config or {})
        # 中央ゲートへ渡す非公開設定(タグ別名・固有名詞)。config["gate"] から注入する。
        gate_cfg = self.config.get("gate")
        self.gate_config: GateConfig = (gate_cfg if isinstance(gate_cfg, GateConfig)
                                        else GateConfig(**(gate_cfg or {})))

    def cfg(self, key: str, default: Any = None) -> Any:
        return self.config.get(key, default)

    def cfg_number(self, key: str, default: float | None = None) -> float | None:
        v = self.config.get(key, default)
        if v is None:
            return None
        if not is_number(v):
            raise ValueError(f"config must be a finite number: {key}")
        return float(v)

    # -- 1. 観測正規化 -------------------------------------------------
    def normalize(self, raw: Mapping[str, Any]) -> Observation:
        if not isinstance(raw, Mapping):
            raise ValueError("observation input must be a mapping")
        hits = find_forbidden_keys(raw)
        if hits:
            raise ValueError(f"forbidden data keys in observation: {hits}")
        data_class = raw.get("data_classification")
        if data_class is not None and is_forbidden_class(data_class, self.gate_config):
            raise ValueError(f"forbidden data classification: {data_class}")
        ts = require_number(raw, "ts", required=True)
        kind = str(raw.get("kind") or "observation")
        metrics, fields = self._normalize(raw)
        clean_metrics = {str(k): float(v) for k, v in metrics.items() if v is not None}
        for k, v in clean_metrics.items():
            if not math.isfinite(v):
                raise ValueError(f"non-finite metric: {k}")
        tags = tuple(str(t) for t in raw.get("tags", ()) if isinstance(t, str))
        return Observation(domain=self.domain_id, kind=kind, ts=float(ts),
                           metrics=clean_metrics, fields=fields, tags=tags)

    @abstractmethod
    def _normalize(self, raw: Mapping[str, Any]) -> tuple[dict[str, float | None], dict[str, Any]]:
        """分野固有の検証と metrics/fields への振り分け。"""

    # -- 2. アクション提案 ---------------------------------------------
    def propose(self, obs: Observation) -> list[ActionProposal]:
        self._check_domain(obs)
        proposals = self._propose(obs)
        # 不変制約に触れる提案は出さない (分野フックで最終検査)。
        safe = [p for p in proposals if not self.check_invariants(obs, p)]
        safe.sort(key=lambda p: (-p.priority, p.action))
        return safe

    @abstractmethod
    def _propose(self, obs: Observation) -> list[ActionProposal]:
        ...

    def make_proposal(self, action: str, rationale: str, priority: float,
                      payload: Mapping[str, Any] | None = None,
                      evidence_required: Sequence[str] = ("result_record",)) -> ActionProposal:
        if not is_number(priority):
            raise ValueError("priority must be a finite number")
        payload = dict(payload or {})
        return ActionProposal(
            domain=self.domain_id, action=action, rationale=rationale,
            priority=max(0.0, min(100.0, float(priority))),
            gate=self.gate_for(action, payload), payload=payload,
            evidence_required=tuple(evidence_required))

    # -- 3. 証拠形式 ---------------------------------------------------
    def evidence_for(self, proposal: ActionProposal, result: Mapping[str, Any]) -> Evidence:
        """実行結果を共通 Evidence 形式へ。内容そのものは保持せずハッシュのみ。"""
        if find_forbidden_keys(result):
            raise ValueError("forbidden data keys in evidence result")
        body = {"domain": self.domain_id, "action": proposal.action,
                "dedupe_key": proposal.dedupe_key, "result": dict(result)}
        blob = canonical(body)
        return Evidence(path=f"domains/{self.domain_id}/{proposal.action}/{proposal.dedupe_key}.json",
                        sha256=sha256_hex(blob), size=len(blob),
                        kind="domain_result", verified=True)

    @staticmethod
    def verify_evidence(evidence: Evidence, proposal: ActionProposal,
                        result: Mapping[str, Any]) -> bool:
        body = {"domain": proposal.domain, "action": proposal.action,
                "dedupe_key": proposal.dedupe_key, "result": dict(result)}
        blob = canonical(body)
        return (evidence.sha256 == sha256_hex(blob) and evidence.size == len(blob)
                and evidence.verified)

    # -- 4. 不変制約フック ---------------------------------------------
    def check_invariants(self, obs: Observation,
                         proposal: ActionProposal | None = None) -> list[str]:
        """違反理由の一覧。空なら合格。分野側は ``_invariants`` を上書きする。"""
        violations: list[str] = []
        if obs.domain != self.domain_id:
            violations.append(f"domain mismatch: {obs.domain} != {self.domain_id}")
        if proposal is not None:
            if proposal.domain != self.domain_id:
                violations.append("proposal domain mismatch")
            if find_forbidden_keys(proposal.payload):
                violations.append("forbidden data keys in proposal payload")
            if proposal.gate.decision == GATE_DENY:
                violations.append(f"hard denied action: {proposal.action}")
        violations.extend(self._invariants(obs, proposal))
        return violations

    def _invariants(self, obs: Observation,
                    proposal: ActionProposal | None) -> list[str]:
        return []

    # -- 5. ゲート要否判定 ---------------------------------------------
    def gate_for(self, action: str, payload: Mapping[str, Any] | None = None) -> GateResult:
        """中央ゲート(safety.gate.classify)へ委譲する。操作分類・禁止分類は共通の正本。"""
        payload = payload or {}
        if find_forbidden_keys(payload):
            return GateResult(GATE_DENY, "forbidden data keys in payload", "dlp")
        data_class = payload.get("data_classification")
        request: dict[str, Any] = {"action": action, "domain": self.domain_id,
                                   "payload": dict(payload)}
        if data_class is not None:
            request["data_tags"] = [data_class]
        for key in ("destination", "data_tags"):
            if key in payload:
                request[key] = payload[key]
        result = classify(request, self.gate_config)
        if result.decision == GATE_ALLOW and (
                action in CROSSING_ACTIONS or action in self.extra_crossing_actions):
            return GateResult(GATE_HOLD, f"crossing action requires user gate: {action}",
                              "crossing")
        return result

    def _check_domain(self, obs: Observation) -> None:
        if obs.domain != self.domain_id:
            raise ValueError(f"observation domain mismatch: {obs.domain} != {self.domain_id}")
