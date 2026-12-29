"""AIR-02 資源プール管理。

枠残量・リセット時刻・枯渇フロア・失効前消化プランを一元追跡する。
課金操作は一切実行しない: 追加投資は提案カード (requires_user=True,
billing_executed=False) を返すだけ。温存指定 (locked) の資源は消費しない。
残量取得そのものは呼び出し側が注入する (CLI 照合は Private 側)。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone


def parse_time(value) -> float | None:
    """epoch 数値 / ISO8601 文字列 / None を epoch 秒へ。解釈不能は None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass
class Resource:
    name: str
    kind: str = "ai_quota"          # ai_quota / gpu / vm / credits 等
    remaining_pct: float | None = None    # 0..100
    remaining_units: float | None = None  # 単位つき残量 (CU・時間等)
    unit: str = ""
    reset_at: float | None = None         # 枠リセット (epoch)
    expires_at: float | None = None       # 失効 (epoch、リセットと別)
    floor_pct: float = 0.0                # 枯渇防止フロア (%)
    emergency_floor_pct: float | None = None
    locked: bool = False                  # 温存指定: ユーザー確認なしに消費しない
    limited_until: float | None = None    # 上限到達中の解除予定
    updated_ts: float = 0.0
    note: str = ""

    def is_limited(self, now: float) -> bool:
        return self.limited_until is not None and self.limited_until > now

    def expiry(self) -> float | None:
        return self.expires_at if self.expires_at is not None else self.reset_at


@dataclass
class AllocationDecision:
    allowed: bool
    resource: str
    reason: str
    alternative: str = ""     # 代替ルート指示 (任意)
    remaining_pct_after: float | None = None


@dataclass
class ExpiryPlanItem:
    resource: str
    task: str
    cost_pct: float
    value: float
    expires_at: float
    hours_left: float


@dataclass
class ExpiryPlan:
    items: list[ExpiryPlanItem] = field(default_factory=list)
    unused: list[dict] = field(default_factory=list)  # 消化先なし (空回ししない)
    billing_executed: bool = False


class ResourcePool:
    def __init__(self, resources=(), *, clock=time.time):
        self._clock = clock
        self._resources: dict[str, Resource] = {}
        for r in resources:
            self.upsert(r)

    # --- 登録・更新 -----------------------------------------------------
    def upsert(self, resource: Resource | dict) -> Resource:
        if isinstance(resource, dict):
            resource = Resource(
                name=str(resource["name"]),
                kind=str(resource.get("kind", "ai_quota")),
                remaining_pct=resource.get("remaining_pct"),
                remaining_units=resource.get("remaining_units"),
                unit=str(resource.get("unit", "")),
                reset_at=parse_time(resource.get("reset_at")),
                expires_at=parse_time(resource.get("expires_at")),
                floor_pct=float(resource.get("floor_pct", 0.0)),
                emergency_floor_pct=resource.get("emergency_floor_pct"),
                locked=bool(resource.get("locked", False)),
                limited_until=parse_time(resource.get("limited_until")),
                note=str(resource.get("note", "")))
        resource.updated_ts = self._clock()
        self._resources[resource.name] = resource
        return resource

    def get(self, name: str) -> Resource | None:
        return self._resources.get(name)

    def names(self) -> list[str]:
        return sorted(self._resources)

    def mark_limited(self, name: str, until) -> Resource:
        """上限到達を記録する (limits/<model>.until 相当)。"""
        r = self._require(name)
        r.limited_until = parse_time(until)
        r.updated_ts = self._clock()
        return r

    def clear_limit(self, name: str) -> None:
        self._require(name).limited_until = None

    def is_available(self, name: str, *, now: float | None = None) -> bool:
        r = self._resources.get(name)
        if r is None:
            return True  # 未追跡は制限なしとして扱う (設定側で追跡を足す)
        return not r.is_limited(self._clock() if now is None else now)

    def available_at(self, name: str) -> float | None:
        r = self._resources.get(name)
        return r.limited_until if r else None

    def _require(self, name: str) -> Resource:
        if name not in self._resources:
            raise KeyError(f"未登録の資源: {name!r}")
        return self._resources[name]

    # --- 割当判定 -------------------------------------------------------
    def can_use(self, name: str, *, cost_pct: float = 0.0,
                emergency: bool = False, now: float | None = None) -> AllocationDecision:
        now = self._clock() if now is None else now
        r = self._resources.get(name)
        if r is None:
            return AllocationDecision(True, name, "untracked")
        if r.locked:
            return AllocationDecision(False, name, "locked_reserved_for_user",
                                      alternative="user_confirmation_required")
        if r.is_limited(now):
            return AllocationDecision(False, name, "rate_limited",
                                      alternative="fallback_to_next_model")
        if r.remaining_pct is not None:
            floor = r.floor_pct
            if emergency and r.emergency_floor_pct is not None:
                floor = min(floor, r.emergency_floor_pct)
            after = r.remaining_pct - cost_pct
            if after < floor:
                return AllocationDecision(
                    False, name,
                    f"below_floor: remaining={r.remaining_pct}% cost={cost_pct}% "
                    f"floor={floor}%",
                    alternative="fallback_to_next_model", remaining_pct_after=after)
            return AllocationDecision(True, name, "ok", remaining_pct_after=after)
        return AllocationDecision(True, name, "ok")

    def consume(self, name: str, *, cost_pct: float = 0.0,
                cost_units: float = 0.0, emergency: bool = False) -> AllocationDecision:
        """判定を通った場合だけ残量を引く。拒否時は残量を変更しない。"""
        decision = self.can_use(name, cost_pct=cost_pct, emergency=emergency)
        if not decision.allowed:
            return decision
        r = self._resources.get(name)
        if r is not None:
            if r.remaining_pct is not None:
                r.remaining_pct = max(0.0, r.remaining_pct - cost_pct)
            if r.remaining_units is not None:
                r.remaining_units = max(0.0, r.remaining_units - cost_units)
            r.updated_ts = self._clock()
        return decision

    # --- 失効前消化 -----------------------------------------------------
    def expiring_within(self, hours: float = 48.0, *,
                        now: float | None = None) -> list[Resource]:
        now = self._clock() if now is None else now
        out = []
        for r in self._resources.values():
            exp = r.expiry()
            if exp is not None and now < exp <= now + hours * 3600 and not r.locked:
                if (r.remaining_pct or 0) > 0 or (r.remaining_units or 0) > 0:
                    out.append(r)
        return sorted(out, key=lambda r: r.expiry() or 0)

    def plan_expiry_use(self, candidate_tasks, *, hours: float = 48.0,
                        now: float | None = None) -> ExpiryPlan:
        """失効 48h 前の残枠に意味のあるタスクだけを割り当てる。

        candidate_tasks: [{name/task, cost_pct, value, resource?(任意)}]
        value<=0 のタスクは空回し消化になるため割り当てない。
        割り当て先が無い残枠は unused として正直に残す。
        """
        now = self._clock() if now is None else now
        tasks = sorted(
            (t for t in candidate_tasks if float(t.get("value", 0)) > 0),
            key=lambda t: -float(t.get("value", 0)) / max(float(t.get("cost_pct", 1)), 1e-9))
        plan = ExpiryPlan()
        used_tasks: set[int] = set()
        for r in self.expiring_within(hours, now=now):
            budget = r.remaining_pct if r.remaining_pct is not None else 100.0
            assigned = 0.0
            for i, t in enumerate(tasks):
                if i in used_tasks:
                    continue
                if t.get("resource") and t["resource"] != r.name:
                    continue
                cost = float(t.get("cost_pct", 0))
                if assigned + cost > budget:
                    continue
                used_tasks.add(i)
                assigned += cost
                exp = r.expiry() or now
                plan.items.append(ExpiryPlanItem(
                    resource=r.name, task=str(t.get("name") or t.get("task") or ""),
                    cost_pct=cost, value=float(t.get("value", 0)),
                    expires_at=exp, hours_left=(exp - now) / 3600))
            if assigned == 0:
                plan.unused.append({"resource": r.name,
                                    "remaining_pct": r.remaining_pct,
                                    "expires_at": r.expiry(),
                                    "reason": "no_meaningful_task"})
        return plan

    # --- 提案 (課金は実行しない) ----------------------------------------
    def investment_proposal(self, *, bottleneck: str, added_cost: str,
                            expected_return: str, free_alternatives) -> dict:
        """追加投資の比較カード。決済・課金APIは一切叩かない。"""
        return {
            "kind": "investment_proposal",
            "bottleneck": bottleneck,
            "added_cost": added_cost,
            "expected_return": expected_return,
            "free_alternatives": list(free_alternatives),
            "requires_user": True,
            "billing_executed": False,
        }

    def snapshot(self, *, now: float | None = None) -> list[dict]:
        now = self._clock() if now is None else now
        rows = []
        for name in self.names():
            r = self._resources[name]
            exp = r.expiry()
            rows.append({
                "name": r.name, "kind": r.kind,
                "remaining_pct": r.remaining_pct,
                "remaining_units": r.remaining_units, "unit": r.unit,
                "reset_at": r.reset_at, "expires_at": r.expires_at,
                "hours_to_expiry": ((exp - now) / 3600) if exp else None,
                "floor_pct": r.floor_pct, "locked": r.locked,
                "limited_until": r.limited_until,
                "available": not r.is_limited(now),
                "updated_ts": r.updated_ts, "note": r.note,
            })
        return rows
