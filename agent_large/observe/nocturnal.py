"""OBS-03 Nocturnal Autonomy Orchestrator: 夜間自律＋Quiet Lock。

就寝〜起床は通知完全サイレント（緊急障害含む）。ただし放置しない:
障害時は分野別 DISABLED を自動で立て（事前レビュー修正D）、未確定の外部効果を
照合待ちにし、朝報告の最上段フラグを立てる。就寝/起床時刻は呼び出し側
（Private Overlay / カレンダー取得側）が注入し、ここに個人の時刻を
ハードコードしない。本番状態は変更せず、状態ファイルは注入された
パスのみに書く。
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Optional

from ..contracts.types import Event


@dataclass(frozen=True)
class SleepWindow:
    """就寝・起床時刻（日跨ぎ可）。例: bedtime 22:00, wake 06:00。"""
    bedtime: time
    wake: time

    def _bounds(self, now: datetime) -> tuple[datetime, datetime]:
        """now を含みうる直近の睡眠区間 [start, end)。"""
        start = datetime.combine(now.date(), self.bedtime, tzinfo=now.tzinfo)
        end = datetime.combine(now.date(), self.wake, tzinfo=now.tzinfo)
        if self.wake <= self.bedtime:      # 日跨ぎ睡眠
            if now.time() < self.wake:     # 深夜〜起床前: 前日就寝から
                start -= timedelta(days=1)
            else:
                end += timedelta(days=1)
        return start, end

    def is_sleeping(self, now: datetime) -> bool:
        start, end = self._bounds(now)
        return start <= now < end

    def phase(self, now: datetime) -> str:
        """N1=就寝直後30分 / N2=深夜本稼働 / N3=起床30分前 / day=日中。"""
        if not self.is_sleeping(now):
            return "day"
        start, end = self._bounds(now)
        if now < start + timedelta(minutes=30):
            return "N1"
        if now >= end - timedelta(minutes=30):
            return "N3"
        return "N2"

    def wake_summary_at(self, now: datetime) -> datetime:
        """起床+5分（睡眠判定は起床予定+5分以降、の既定）。"""
        _, end = self._bounds(now)
        if end <= now:
            end += timedelta(days=1)
        return end + timedelta(minutes=5)


@dataclass
class NightTask:
    task_id: str
    title: str
    domain: str = ""
    priority: int = 50
    est_minutes: int = 30
    requires_user_gate: bool = False   # 越境等は夜間に実行しない
    deadline_ts: Optional[float] = None


@dataclass
class DisabledDomain:
    domain: str
    reason: str
    since_iso: str
    pending_effects: list = field(default_factory=list)  # 照合待ち外部効果


class NocturnalOrchestrator:
    def __init__(self, window: SleepWindow, state_path: Optional[str] = None):
        self.window = window
        self.state_path = Path(state_path) if state_path else None
        self.disabled: dict[str, DisabledDomain] = {}
        self.morning_queue: list[dict] = []   # 朝ダイジェスト行き通知
        self.night_results: list[dict] = []   # 夜間成果
        self._load()

    # -- 状態永続化（注入パスのみ・原子的） ------------------------------
    def _load(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.disabled = {d: DisabledDomain(**v)
                             for d, v in raw.get("disabled", {}).items()}
            self.morning_queue = raw.get("morning_queue", [])
            self.night_results = raw.get("night_results", [])
        except (ValueError, TypeError, OSError):
            self.disabled, self.morning_queue, self.night_results = {}, [], []

    def _save(self) -> None:
        if not self.state_path:
            return
        payload = {"disabled": {d: vars(v) for d, v in self.disabled.items()},
                   "morning_queue": self.morning_queue,
                   "night_results": self.night_results}
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.state_path.parent),
                                   prefix=".nocturnal-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, self.state_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # -- Quiet Lock --------------------------------------------------------
    def should_notify(self, now: datetime, urgency: str = "normal") -> bool:
        """睡眠中は緊急でも通知しない（修正D: 代わりに自動安全停止）。"""
        return not self.window.is_sleeping(now)

    def notify_or_queue(self, now: datetime, message: str,
                        urgency: str = "normal", domain: str = "") -> str:
        """通知可なら 'notify'、睡眠中なら朝キューへ積んで 'queued'。"""
        if self.should_notify(now, urgency):
            return "notify"
        self.morning_queue.append(
            {"message": message, "urgency": urgency, "domain": domain,
             "queued_at": now.isoformat()})
        self._save()
        return "queued"

    # -- 障害時自動安全停止（修正D） ---------------------------------------
    def report_failure(self, now: datetime, domain: str, reason: str,
                       pending_effects: Optional[list] = None) -> Event:
        """分野を DISABLED にし朝報告最上段フラグを立てる。通知はしない。"""
        entry = self.disabled.get(domain)
        if entry is None:
            entry = DisabledDomain(domain=domain, reason=reason,
                                   since_iso=now.isoformat())
            self.disabled[domain] = entry
        else:
            entry.reason = reason
        for eff in pending_effects or []:
            if eff not in entry.pending_effects:
                entry.pending_effects.append(eff)  # 再実行せず照合待ち
        self._save()
        return Event(component="OBS-03", type="domain_disabled",
                     ts=now.timestamp(),
                     payload={"domain": domain, "reason": reason,
                              "disabled_key": f"DISABLED.domain.{domain}",
                              "morning_top": True,
                              "pending_effects": list(entry.pending_effects),
                              "notified": False})

    def is_domain_enabled(self, domain: str) -> bool:
        return domain not in self.disabled

    def reenable(self, domain: str, *, confirmed: bool) -> bool:
        """再有効化は明示確認がある時だけ（自動では戻さない）。"""
        if not confirmed or domain not in self.disabled:
            return False
        del self.disabled[domain]
        self._save()
        return True

    # -- 夜間計画 ------------------------------------------------------------
    def plan_night(self, tasks: list[NightTask],
                   budget_minutes: int) -> dict:
        """予算内で夜間に回すタスクを選ぶ。DISABLED分野・ユーザーゲート必須は除外。"""
        eligible, held = [], []
        for t in tasks:
            if not self.is_domain_enabled(t.domain):
                held.append({"task_id": t.task_id, "reason": "domain_disabled"})
            elif t.requires_user_gate:
                held.append({"task_id": t.task_id, "reason": "user_gate"})
            else:
                eligible.append(t)
        eligible.sort(key=lambda t: (-t.priority,
                                     t.deadline_ts if t.deadline_ts is not None
                                     else float("inf"), t.task_id))
        selected, used = [], 0
        for t in eligible:
            if used + t.est_minutes <= budget_minutes:
                selected.append(t)
                used += t.est_minutes
            else:
                held.append({"task_id": t.task_id, "reason": "budget"})
        return {"selected": selected, "held": held,
                "used_minutes": used, "budget_minutes": budget_minutes}

    def record_result(self, task_id: str, summary: str, ok: bool = True) -> None:
        self.night_results.append({"task_id": task_id, "summary": summary,
                                   "ok": ok})
        self._save()

    # -- 朝報告 ---------------------------------------------------------------
    def morning_report(self, now: datetime) -> dict:
        """最上段=DISABLED分野、次に夜間成果、次に溜まった通知。"""
        top = [{"domain": d.domain, "reason": d.reason, "since": d.since_iso,
                "pending_effects": list(d.pending_effects)}
               for d in sorted(self.disabled.values(), key=lambda x: x.domain)]
        return {"generated_at": now.isoformat(),
                "summary_at": self.window.wake_summary_at(now).isoformat(),
                "top_alerts": top,               # 朝報告最上段
                "night_results": list(self.night_results),
                "queued_notifications": list(self.morning_queue)}

    def ack_morning_report(self) -> None:
        """朝報告を届けたら成果・通知キューを空にする（DISABLEDは残す）。"""
        self.night_results, self.morning_queue = [], []
        self._save()
