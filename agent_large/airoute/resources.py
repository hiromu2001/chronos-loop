"""AIR-02 資源プール管理。

枠残量・リセット時刻・枯渇フロア・失効前消化プランを一元追跡する。
課金操作は一切実行しない: 追加投資は提案カード (requires_user=True,
billing_executed=False) を返すだけ。温存指定 (locked) の資源は消費しない。
残量取得そのものは呼び出し側が注入する (CLI 照合は Private 側)。
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path


# 解除予定として信じてよい最大の先読み。これを超える値は「異常に長い延期」として
# 再確認対象にする (AST-01)。週次の枠でも8日を超えない。
MAX_LIMIT_HORIZON_SECONDS = 8 * 86400
# 利用可否を確認できない時の既定の再確認間隔 (AST-03)。
DEFAULT_RECHECK_SECONDS = 900.0
# 「利用可能を確認した」と言ってよい観測の出所。ファイルに書かれた時刻を読んだ
# だけでは、モデルが応答した証拠にならない (AST-02)。
AVAILABILITY_EVIDENCE_SOURCES = frozenset({"work_response", "host_check"})


class TimeZoneRequired(ValueError):
    """時差のない日時文字列。UTCなどで補完せず、解除時刻として受理しない (AST-01)。"""


def _parse_time_text(text: str) -> tuple[float | None, str]:
    """(epoch または None, 状態)。状態は ok / no_timezone / invalid / missing。"""
    text = text.strip()
    if not text:
        return None, "missing"
    try:
        return float(text), "ok"
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, "invalid"
    if dt.tzinfo is None:
        # 時差が無い日時を、特定の時差 (UTC) だと決めつけない (AST-01)。
        return None, "no_timezone"
    return dt.timestamp(), "ok"


def parse_time(value) -> float | None:
    """epoch 数値 / 時差つきISO8601文字列 / None を epoch 秒へ。

    解釈不能と、時差のない日時文字列は None（UTC補完しない。AST-01）。
    なぜ None かを区別したい呼び出し側は ``read_limit_time`` を使う。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    return _parse_time_text(str(value))[0]


def parse_time_strict(value, name: str = "time") -> float | None:
    """設定・記録への書込み用。時差のない日時は TimeZoneRequired で拒否する。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} は日時として解釈できない: {value!r}")
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError(f"{name} は有限の数値でなければならない: {value!r}")
        return float(value)
    epoch, state = _parse_time_text(str(value))
    if state == "no_timezone":
        raise TimeZoneRequired(
            f"{name} に時差がありません。時差つき (例: +09:00 / Z) で記録してください")
    if state == "missing":
        return None
    if epoch is None:
        raise ValueError(f"{name} は日時として解釈できない")
    return epoch


@dataclass(frozen=True)
class LimitTimeReading:
    """解除予定の読取結果。値だけでなく「信じてよいか」を持つ (AST-01)。

    status: ok / missing / no_timezone / invalid / implausible_horizon /
            contradicts_observation
    ``usable`` が真のときだけ ``epoch`` を解除予定として使える。"""
    epoch: float | None
    status: str
    detail: str = ""

    @property
    def usable(self) -> bool:
        return self.status == "ok" and self.epoch is not None


def read_limit_time(value, *, now: float, observed_at: float | None = None,
                    max_horizon: float = MAX_LIMIT_HORIZON_SECONDS
                    ) -> LimitTimeReading:
    """解除予定の文字列・数値を、記録の整合性まで確認して読む (AST-01)。

    - 時差なし → no_timezone（UTC補完しない。再確認対象）
    - 解釈不能 → invalid
    - 現在より ``max_horizon`` より先 → implausible_horizon（異常に長い延期）
    - 記録した日時 (observed_at) 以前の解除予定 → contradicts_observation
    """
    if value is None:
        return LimitTimeReading(None, "missing")
    if isinstance(value, bool):
        return LimitTimeReading(None, "invalid")
    if isinstance(value, (int, float)):
        epoch, state = float(value), "ok"
        if not math.isfinite(epoch):
            return LimitTimeReading(None, "invalid")
    else:
        epoch, state = _parse_time_text(str(value))
    if state != "ok" or epoch is None:
        return LimitTimeReading(None, state if state != "ok" else "invalid")
    if epoch - now > max_horizon:
        return LimitTimeReading(epoch, "implausible_horizon",
                                f"horizon>{max_horizon:.0f}s")
    if observed_at is not None and epoch <= observed_at:
        return LimitTimeReading(epoch, "contradicts_observation",
                                "reset_not_after_observation")
    return LimitTimeReading(epoch, "ok")


def _valid_cost(value, name="cost_pct") -> float:
    """費用は有限の非負数だけ (PRE-C10)。bool/文字列/NaN/無限大/負数は拒否。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} は有限の非負数でなければならない: {value!r}")
    out = float(value)
    if not math.isfinite(out) or out < 0:
        raise ValueError(f"{name} は有限の非負数でなければならない: {value!r}")
    return out


def _valid_optional_amount(value, name, *, maximum=None):
    if value is None:
        return None
    out = _valid_cost(value, name)
    if maximum is not None and out > maximum:
        raise ValueError(f"{name} は {maximum} 以下でなければならない: {value!r}")
    return out


def _validate_resource(r: "Resource") -> "Resource":
    r.remaining_pct = _valid_optional_amount(
        r.remaining_pct, "remaining_pct", maximum=100.0)
    r.remaining_units = _valid_optional_amount(
        r.remaining_units, "remaining_units")
    r.floor_pct = _valid_optional_amount(r.floor_pct, "floor_pct",
                                         maximum=100.0) or 0.0
    r.emergency_floor_pct = _valid_optional_amount(
        r.emergency_floor_pct, "emergency_floor_pct", maximum=100.0)
    for fname in ("reset_at", "expires_at", "limited_until", "updated_ts",
                  "limit_observed_at"):
        v = getattr(r, fname)
        if v is not None:
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not math.isfinite(float(v)):
                raise ValueError(f"{fname} は有限の数値でなければならない: {v!r}")
            setattr(r, fname, float(v))
    if not isinstance(r.locked, bool):
        raise ValueError("locked は bool でなければならない")
    return r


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
    # 解除予定の出所 (AST-02)。新しい信頼できる観測を優先し、競合は未確認にする。
    limit_observed_at: float | None = None   # 解除予定を観測・記録した日時
    limit_source: str = ""                   # provider_limit_response / host_check / ...
    limit_revision: int = 0                  # 記録の版 (更新ごとに増える)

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
    def __init__(self, resources=(), *, clock=time.time,
                 allow_untracked: bool = False):
        self._clock = clock
        self._allow_untracked = bool(allow_untracked)
        self._lock = threading.RLock()
        self._reservations: dict[str, tuple[str, float, float]] = {}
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
                reset_at=parse_time_strict(resource.get("reset_at"), "reset_at"),
                expires_at=parse_time_strict(resource.get("expires_at"),
                                             "expires_at"),
                floor_pct=resource.get("floor_pct", 0.0),
                emergency_floor_pct=resource.get("emergency_floor_pct"),
                locked=resource.get("locked", False),
                limited_until=parse_time_strict(resource.get("limited_until"),
                                                "limited_until"),
                note=str(resource.get("note", "")),
                limit_observed_at=resource.get("limit_observed_at"),
                limit_source=str(resource.get("limit_source", "")),
                limit_revision=int(resource.get("limit_revision", 0) or 0))
        _validate_resource(resource)
        with self._lock:
            resource.updated_ts = self._clock()
            if resource.limited_until is not None \
                    and resource.limit_observed_at is None:
                resource.limit_observed_at = resource.updated_ts
            self._resources[resource.name] = resource
            return resource

    def get(self, name: str) -> Resource | None:
        with self._lock:
            return self._resources.get(name)

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._resources)

    def mark_limited(self, name: str, until, *, source: str = "",
                     observed_at: float | None = None) -> Resource:
        """上限到達を記録する (limits/<model>.until 相当)。

        時差のない日時文字列は受理しない (AST-01)。観測日時・出所・版を残し、
        古い通知が遅れて届いても新しい観測を巻き戻さない (AST-02)。
        until が None の場合は、上限情報なし（解除予定を記録しない）。"""
        epoch = parse_time_strict(until, "limited_until")
        with self._lock:
            r = self._require(name)
            seen = float(self._clock() if observed_at is None else observed_at)
            if r.limit_observed_at is not None and seen < r.limit_observed_at:
                return r  # 遅れて届いた古い観測。新しい記録を巻き戻さない
            r.limited_until = epoch
            r.limit_observed_at = seen
            r.limit_source = str(source or "")
            r.limit_revision = int(r.limit_revision) + 1
            r.updated_ts = self._clock()
            return r

    def record_available(self, name: str, *, observed_at: float | None = None,
                         source: str = "work_response") -> Resource:
        """実際の応答成功を記録し、それより古い上限記録を失効させる (AST-02)。

        遅れて届いた古い上限観測（observed_at が成功より前）は無視される。
        出所は応答成功の証拠 (work_response / host_check) だけ。ファイルを読んだ
        だけの観測を「利用可能」へ昇格させない。"""
        if source not in AVAILABILITY_EVIDENCE_SOURCES:
            raise ValueError(
                f"応答成功の出所は {sorted(AVAILABILITY_EVIDENCE_SOURCES)} だけ: "
                f"{source!r}")
        with self._lock:
            r = self._require(name)
            seen = float(self._clock() if observed_at is None else observed_at)
            if r.limit_observed_at is not None and seen < r.limit_observed_at:
                return r
            r.limited_until = None
            r.limit_observed_at = seen
            r.limit_source = str(source or "")
            r.limit_revision = int(r.limit_revision) + 1
            r.updated_ts = self._clock()
            return r

    def limit_observation(self, name: str) -> dict | None:
        """解除予定の観測記録 (出所・観測日時・版)。未登録は None。"""
        with self._lock:
            r = self._resources.get(name)
            if r is None:
                return None
            confirmed = (r.limited_until is None
                         and r.limit_observed_at is not None
                         and r.limit_source in AVAILABILITY_EVIDENCE_SOURCES)
            return {"limited_until": r.limited_until,
                    "observed_at": (r.limit_observed_at
                                    if r.limit_observed_at is not None
                                    else (r.updated_ts or None)),
                    "source": r.limit_source, "revision": r.limit_revision,
                    # 応答成功の証拠があるときだけ「確認済み」。それ以外は未確認
                    "availability": ("available_confirmed" if confirmed
                                     else "limit_recorded"
                                     if r.limited_until is not None
                                     else "unverified")}

    def clear_limit(self, name: str) -> None:
        with self._lock:
            self._require(name).limited_until = None

    def is_available(self, name: str, *, now: float | None = None) -> bool:
        with self._lock:
            r = self._resources.get(name)
            if r is None:
                return self._allow_untracked
            return not r.is_limited(self._clock() if now is None else now)

    def available_at(self, name: str) -> float | None:
        with self._lock:
            r = self._resources.get(name)
            return r.limited_until if r else None

    def _require(self, name: str) -> Resource:
        if name not in self._resources:
            raise KeyError(f"未登録の資源: {name!r}")
        return self._resources[name]

    # --- 割当判定 -------------------------------------------------------
    def _can_use_unlocked(self, name: str, *, cost_pct: float = 0.0,
                          emergency: bool = False,
                          now: float | None = None) -> AllocationDecision:
        cost_pct = _valid_cost(cost_pct)
        now = self._clock() if now is None else now
        r = self._resources.get(name)
        if r is None:
            if self._allow_untracked:
                return AllocationDecision(True, name, "untracked")
            return AllocationDecision(False, name, "untracked_resource",
                                      alternative="register_resource_first")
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

    def can_use(self, name: str, *, cost_pct: float = 0.0,
                emergency: bool = False, now: float | None = None) -> AllocationDecision:
        with self._lock:
            return self._can_use_unlocked(name, cost_pct=cost_pct,
                                          emergency=emergency, now=now)

    def consume(self, name: str, *, cost_pct: float = 0.0,
                cost_units: float = 0.0, emergency: bool = False) -> AllocationDecision:
        """判定を通った場合だけ残量を引く。拒否時は残量を変更しない。"""
        cost_pct = _valid_cost(cost_pct)
        cost_units = _valid_cost(cost_units, "cost_units")
        with self._lock:
            decision = self._can_use_unlocked(name, cost_pct=cost_pct,
                                              emergency=emergency)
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

    # --- 送信前の予約 (P0-04) ------------------------------------------
    def reserve(self, name: str, *, cost_pct: float = 0.0,
                emergency: bool = False) -> str | None:
        """判定と引当てを1つの操作で行う。通れば予約IDを返し、拒否は None。

        送信前に引き当てるので、並行実行が同じ残量を二重に使わない。
        未確定 (結果不明) の送信は予約を維持し、確実に未送信と分かったときだけ
        release する。成功時は settle (予約を確定消費として残す)。"""
        cost_pct = _valid_cost(cost_pct)
        with self._lock:
            decision = self._can_use_unlocked(name, cost_pct=cost_pct,
                                              emergency=emergency)
            if not decision.allowed:
                return None
            r = self._resources.get(name)
            if r is not None and r.remaining_pct is not None:
                r.remaining_pct = max(0.0, r.remaining_pct - cost_pct)
                r.updated_ts = self._clock()
            rid = f"rsv-{uuid.uuid4().hex[:16]}"
            self._reservations[rid] = (name, float(cost_pct), float(self._clock()))
            return rid

    def settle(self, reservation_id: str) -> bool:
        """成功時に予約を確定消費として閉じる (残量は引かれたまま維持)。"""
        with self._lock:
            return self._reservations.pop(str(reservation_id), None) is not None

    def release(self, reservation_id: str) -> bool:
        """未送信が確実なときだけ予約を戻す。"""
        with self._lock:
            rec = self._reservations.pop(str(reservation_id), None)
            if rec is None:
                return False
            name, cost_pct, _ = rec
            r = self._resources.get(name)
            if r is not None and r.remaining_pct is not None:
                r.remaining_pct = min(100.0, r.remaining_pct + cost_pct)
                r.updated_ts = self._clock()
            return True

    def reserved(self) -> list[str]:
        with self._lock:
            return sorted(self._reservations)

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
        def _task_ok(t):
            try:
                return _valid_cost(t.get("value", 0), "value") > 0 and \
                    _valid_cost(t.get("cost_pct", 0)) >= 0
            except (ValueError, AttributeError):
                return False
        tasks = sorted(
            (t for t in candidate_tasks if _task_ok(t)),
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
                "limit_observed_at": r.limit_observed_at,
                "limit_source": r.limit_source,
                "limit_revision": r.limit_revision,
            })
        return rows


class FileResourcePool(ResourcePool):
    """複数プロセスで共有する永続利用枠 (P0-04)。

    各操作はファイルロックの下で最新状態を読み直し、変更は一時ファイルから
    fsync + os.replace + 親ディレクトリ同期で原子的に保存する。"""

    def __init__(self, path, resources=(), *, clock=time.time,
                 allow_untracked: bool = False):
        self.path = Path(path)
        self._lock_path = self.path.with_name(self.path.name + ".lock")
        super().__init__(clock=clock, allow_untracked=allow_untracked)
        if resources:
            with self._file_locked():
                self._sync_from_disk()
                for r in resources:
                    if isinstance(r, dict):
                        name = str(r["name"])
                    else:
                        name = r.name
                    if name not in self._resources:
                        super().upsert(r)
                self._flush_to_disk()

    @contextmanager
    def _file_locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _sync_from_disk(self) -> None:
        if not self.path.exists():
            self._resources = {}
            self._reservations = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("quota pool state is corrupt") from exc
        if not isinstance(raw, dict):
            raise RuntimeError("quota pool state is corrupt")
        res_map = {}
        for name, d in (raw.get("resources") or {}).items():
            if not isinstance(d, dict):
                raise RuntimeError("quota pool state is corrupt")
            try:
                res_map[str(name)] = _validate_resource(Resource(
                name=str(d["name"]),
                kind=str(d.get("kind", "ai_quota")),
                remaining_pct=d.get("remaining_pct"),
                remaining_units=d.get("remaining_units"),
                unit=str(d.get("unit", "")),
                reset_at=d.get("reset_at"),
                expires_at=d.get("expires_at"),
                floor_pct=d.get("floor_pct", 0.0),
                emergency_floor_pct=d.get("emergency_floor_pct"),
                locked=d.get("locked", False),
                limited_until=d.get("limited_until"),
                updated_ts=d.get("updated_ts", 0.0),
                note=str(d.get("note", "")),
                limit_observed_at=d.get("limit_observed_at"),
                limit_source=str(d.get("limit_source", "")),
                limit_revision=int(d.get("limit_revision", 0) or 0)))
            except (ValueError, KeyError, TypeError) as exc:
                raise RuntimeError("quota pool state is corrupt") from exc
        rsv_map = {}
        for rid, rec in (raw.get("reservations") or {}).items():
            if not (isinstance(rec, list) and len(rec) == 3):
                raise RuntimeError("quota pool state is corrupt")
            try:
                rsv_map[str(rid)] = (str(rec[0]), _valid_cost(rec[1]),
                                     _valid_cost(rec[2], "reserved_at"))
            except ValueError as exc:
                raise RuntimeError("quota pool state is corrupt") from exc
        self._resources = res_map
        self._reservations = rsv_map

    def _flush_to_disk(self) -> None:
        data = {
            "resources": {k: asdict(v) for k, v in self._resources.items()},
            "reservations": {k: list(v) for k, v in self._reservations.items()},
        }
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                   prefix=".quota-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, sort_keys=True, allow_nan=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            dfd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def upsert(self, resource: Resource | dict) -> Resource:
        with self._file_locked():
            self._sync_from_disk()
            res = super().upsert(resource)
            self._flush_to_disk()
            return res

    def get(self, name: str) -> Resource | None:
        with self._file_locked():
            self._sync_from_disk()
            return super().get(name)

    def names(self) -> list[str]:
        with self._file_locked():
            self._sync_from_disk()
            return super().names()

    def mark_limited(self, name: str, until, *, source: str = "",
                     observed_at: float | None = None) -> Resource:
        with self._file_locked():
            self._sync_from_disk()
            res = super().mark_limited(name, until, source=source,
                                       observed_at=observed_at)
            self._flush_to_disk()
            return res

    def record_available(self, name: str, *, observed_at: float | None = None,
                         source: str = "work_response") -> Resource:
        with self._file_locked():
            self._sync_from_disk()
            res = super().record_available(name, observed_at=observed_at,
                                           source=source)
            self._flush_to_disk()
            return res

    def limit_observation(self, name: str) -> dict | None:
        with self._file_locked():
            self._sync_from_disk()
            return super().limit_observation(name)

    def clear_limit(self, name: str) -> None:
        with self._file_locked():
            self._sync_from_disk()
            super().clear_limit(name)
            self._flush_to_disk()

    def is_available(self, name: str, *, now: float | None = None) -> bool:
        with self._file_locked():
            self._sync_from_disk()
            return super().is_available(name, now=now)

    def available_at(self, name: str) -> float | None:
        with self._file_locked():
            self._sync_from_disk()
            return super().available_at(name)

    def can_use(self, name: str, *, cost_pct: float = 0.0,
                emergency: bool = False, now: float | None = None) -> AllocationDecision:
        with self._file_locked():
            self._sync_from_disk()
            return super().can_use(name, cost_pct=cost_pct,
                                 emergency=emergency, now=now)

    def consume(self, name: str, *, cost_pct: float = 0.0,
                cost_units: float = 0.0, emergency: bool = False) -> AllocationDecision:
        with self._file_locked():
            self._sync_from_disk()
            decision = super().consume(name, cost_pct=cost_pct,
                                       cost_units=cost_units,
                                       emergency=emergency)
            if decision.allowed:
                self._flush_to_disk()
            return decision

    def reserve(self, name: str, *, cost_pct: float = 0.0,
                emergency: bool = False) -> str | None:
        with self._file_locked():
            self._sync_from_disk()
            rid = super().reserve(name, cost_pct=cost_pct, emergency=emergency)
            if rid is not None:
                self._flush_to_disk()
            return rid

    def settle(self, reservation_id: str) -> bool:
        with self._file_locked():
            self._sync_from_disk()
            ok = super().settle(reservation_id)
            if ok:
                self._flush_to_disk()
            return ok

    def release(self, reservation_id: str) -> bool:
        with self._file_locked():
            self._sync_from_disk()
            ok = super().release(reservation_id)
            if ok:
                self._flush_to_disk()
            return ok

    def reserved(self) -> list[str]:
        with self._file_locked():
            self._sync_from_disk()
            return super().reserved()

    def snapshot(self, *, now: float | None = None) -> list[dict]:
        with self._file_locked():
            self._sync_from_disk()
            return super().snapshot(now=now)
