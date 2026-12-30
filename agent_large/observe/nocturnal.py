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
from ..safety.killswitch import KillSwitch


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
        """直近の睡眠区間に対応する起床+5分（当日分の回収時刻）。

        起床後5分までは当日分を選び、時刻を過ぎても未報告なら当日分を
        1回回収できるよう過去時刻のまま返す。次回予定は
        next_wake_summary_at で別に計算し、配信済み判定と混同しない。
        """
        # 直近の就寝開始（今日または昨日）から対応する起床を求める。
        bed_today = datetime.combine(now.date(), self.bedtime, tzinfo=now.tzinfo)
        bed_start = bed_today if bed_today <= now else bed_today - timedelta(days=1)
        wake = datetime.combine(bed_start.date(), self.wake, tzinfo=now.tzinfo)
        if wake <= bed_start:  # 日跨ぎ睡眠
            wake += timedelta(days=1)
        return wake + timedelta(minutes=5)

    def next_wake_summary_at(self, now: datetime) -> datetime:
        """now より後にある次の起床+5分（次回予定の計算専用）。"""
        candidate = self.wake_summary_at(now)
        while candidate <= now:
            candidate += timedelta(days=1)
        return candidate

    def wake_summary_due(self, now: datetime) -> bool:
        """当日分の朝報告時刻に達しているか（配信済みかどうかは別管理）。"""
        return self.wake_summary_at(now) <= now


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
        # 状態ファイル破損時は自動で再開しない（フェイルクローズ）。
        self.state_corrupt: bool = False
        self._load()

    @property
    def killswitch(self) -> KillSwitch | None:
        """停止判断の共通窓口。状態ファイルと同じディレクトリを見る。"""
        return KillSwitch(self.state_path.parent) if self.state_path else None

    # -- 状態永続化（注入パスのみ・原子的） ------------------------------
    def _load(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("night state is not an object")
            disabled = {d: DisabledDomain(**v)
                        for d, v in raw.get("disabled", {}).items()}
            morning_queue = raw.get("morning_queue", [])
            night_results = raw.get("night_results", [])
            if not isinstance(morning_queue, list) or not isinstance(night_results, list):
                raise ValueError("night state queues are not lists")
        except (ValueError, TypeError, OSError, AttributeError):
            # 破損した停止情報を「停止なし」に読み替えない。内容は保持し、
            # 明示確認を経た clear_corrupt_state まで自動実行を保留する。
            self.disabled, self.morning_queue, self.night_results = {}, [], []
            self.state_corrupt = True
            return
        self.disabled = disabled
        self.morning_queue = morning_queue
        self.night_results = night_results

    def clear_corrupt_state(self, *, confirmed: bool) -> bool:
        """破損状態の明示解除。破損ファイルは退避して保持する（削除しない）。"""
        if not confirmed or not self.state_corrupt or not self.state_path:
            return False
        aside = self.state_path.with_name(
            self.state_path.name + ".corrupt-"
            + datetime.now().strftime("%Y%m%dT%H%M%S"))
        if aside.exists():
            return False
        os.replace(self.state_path, aside)
        self.state_corrupt = False
        self._save()
        return True

    def _save(self) -> None:
        if not self.state_path:
            return
        if self.state_corrupt:
            raise RuntimeError(
                "night state is corrupt; automatic execution held "
                "until explicit clear_corrupt_state(confirmed=True)")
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
        # 共通の停止窓口にも立てる。夜間JSONが壊れても停止が消えない。
        ks = self.killswitch
        if ks is not None:
            try:
                ks.trip("domain", domain, reason=reason,
                        now=now.timestamp())
            except ValueError:
                pass  # 分野名がファイル名に使えない場合はJSON側の停止で守る
        return Event(component="OBS-03", type="domain_disabled",
                     ts=now.timestamp(),
                     payload={"domain": domain, "reason": reason,
                              "disabled_key": f"DISABLED.domain.{domain}",
                              "morning_top": True,
                              "pending_effects": list(entry.pending_effects),
                              "notified": False})

    def stop_reason(self, domain: str) -> str:
        """自動実行を止める理由。空文字なら実行可。"""
        if self.state_corrupt:
            return "night_state_corrupt"
        if domain in self.disabled:
            return f"domain_disabled:{self.disabled[domain].reason}"
        ks = self.killswitch
        if ks is not None:
            try:
                ok, reason = ks.check_automatic(domain)
            except ValueError:
                # 不正な名前の確認不能は実行可にしない (保留)
                ok, reason = False, "stop_state_unreadable"
            if not ok:
                return reason
        return ""

    def is_domain_enabled(self, domain: str) -> bool:
        return not self.stop_reason(domain)

    def reenable(self, domain: str, *, confirmed: bool,
                 expected_generation: int | None = None) -> bool:
        """再有効化は明示確認と期待世代がある時だけ（自動では戻さない。P0-08）。"""
        if not confirmed or self.state_corrupt:
            return False
        ks = self.killswitch
        cleared = False
        if ks is not None:
            if expected_generation is None:
                return False
            try:
                cleared = ks.clear("domain", domain,
                                   expected_generation=expected_generation)
                still_stopped = (not cleared) and (
                    ks._read("domain", domain) is not None)
            except (ValueError, RuntimeError, OSError):
                return False
            if still_stopped:
                # 世代不一致などで物理的な停止が残っている間は、内部の無効化
                # 記録も残して失敗を返す (停止情報の二つの表現を食い違わせない)。
                return False
        was_disabled = domain in self.disabled
        if was_disabled:
            del self.disabled[domain]
            self._save()
        return was_disabled or cleared

    # -- 夜間計画 ------------------------------------------------------------
    def plan_night(self, tasks: list[NightTask],
                   budget_minutes: int) -> dict:
        """予算内で夜間に回すタスクを選ぶ。DISABLED分野・ユーザーゲート必須は除外。"""
        eligible, held = [], []
        for t in tasks:
            stop = self.stop_reason(t.domain)
            if stop:
                held.append({"task_id": t.task_id, "reason": "domain_disabled",
                             "detail": stop})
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
        if self.state_corrupt:
            top.insert(0, {"domain": "*", "reason": "night_state_corrupt",
                           "since": "", "pending_effects": []})
        ks = self.killswitch
        return {"generated_at": now.isoformat(),
                "state_corrupt": self.state_corrupt,
                "stop_headlines": ks.morning_headlines() if ks else [],
                "summary_at": self.window.wake_summary_at(now).isoformat(),
                "summary_due": self.window.wake_summary_due(now),
                "next_summary_at": self.window.next_wake_summary_at(now).isoformat(),
                "top_alerts": top,               # 朝報告最上段
                "night_results": list(self.night_results),
                "queued_notifications": list(self.morning_queue)}

    def ack_morning_report(self) -> None:
        """朝報告を届けたら成果・通知キューを空にする（DISABLEDは残す）。"""
        self.night_results, self.morning_queue = [], []
        self._save()
