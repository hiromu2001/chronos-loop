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
    for fname in ("reset_at", "expires_at", "limited_until", "updated_ts"):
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
                reset_at=parse_time(resource.get("reset_at")),
                expires_at=parse_time(resource.get("expires_at")),
                floor_pct=resource.get("floor_pct", 0.0),
                emergency_floor_pct=resource.get("emergency_floor_pct"),
                locked=resource.get("locked", False),
                limited_until=parse_time(resource.get("limited_until")),
                note=str(resource.get("note", "")))
        _validate_resource(resource)
        with self._lock:
            resource.updated_ts = self._clock()
            self._resources[resource.name] = resource
            return resource

    def get(self, name: str) -> Resource | None:
        with self._lock:
            return self._resources.get(name)

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._resources)

    def mark_limited(self, name: str, until) -> Resource:
        """上限到達を記録する (limits/<model>.until 相当)。"""
        with self._lock:
            r = self._require(name)
            r.limited_until = parse_time(until)
            r.updated_ts = self._clock()
            return r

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
                note=str(d.get("note", ""))))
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

    def mark_limited(self, name: str, until) -> Resource:
        with self._file_locked():
            self._sync_from_disk()
            res = super().mark_limited(name, until)
            self._flush_to_disk()
            return res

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
