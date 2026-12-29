"""AIR-01 設定駆動マルチAIルーター・判定連鎖器。

実行器 (executor) は注入式: executor(model_spec, prompt) -> str。
本モジュール自体は外部AIを呼ばない (課金・外部送信なし)。
判定連鎖は設定順 (既定 tier1→tier2→tier3)。上限時は待たず即次段へ進み、
飛ばした上位は再審バックログへ登録する。越境など必須モデル指定時は
下位で代替せず held として返す (安全ゲートは SAF トラックと二重に守る)。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from ..safety.enforce import check_before_effect, peek_before_effect
from .config import ModelSpec, RoutingPolicy, load_policy
from .resources import ResourcePool, parse_time
from .store import RereviewBacklog, TranscriptRecord, TranscriptStore


class RateLimitError(Exception):
    """実行器が上限到達を通知する例外。until は解除予定 (epoch/ISO)。"""

    def __init__(self, message: str = "rate_limited", *, until=None):
        super().__init__(message)
        self.until = parse_time(until)


class ExecutorError(Exception):
    """上限以外の実行失敗。次段へフォールバックする。"""


@dataclass
class Attempt:
    model_key: str
    effort: str
    outcome: str            # ok / skipped_limited / rate_limited / error / below_floor
    detail: str = ""
    available_at: float | None = None


@dataclass
class RouteOutcome:
    status: str             # ok / held / failed
    task_kind: str
    answer: str = ""
    used_model: str = ""
    effort: str = ""
    attempts: list[Attempt] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)   # 飛ばした上位モデル
    backlog_entry_ids: list[str] = field(default_factory=list)
    transcript: TranscriptRecord | None = None
    hold_reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class Router:
    def __init__(self, policy, *, executor=None, executors: dict | None = None,
                 pool: ResourcePool | None = None,
                 transcript_store: TranscriptStore | None = None,
                 backlog: RereviewBacklog | None = None,
                 clock=time.time):
        self.policy: RoutingPolicy = load_policy(policy)
        self._executor = executor
        self._executors = dict(executors or {})
        self.pool = pool
        self.transcripts = transcript_store
        self.backlog = backlog
        self._clock = clock

    # --- 設定の無停止変更 -------------------------------------------------
    def reload_policy(self, source) -> RoutingPolicy:
        """モデル・エフォート・フォールバック順を設定変更だけで切り替える。"""
        self.policy = load_policy(source)
        return self.policy

    def apply_overrides(self, raw: dict) -> RoutingPolicy:
        self.policy = self.policy.with_overrides(raw)
        return self.policy

    # --- 実行 -------------------------------------------------------------
    def _executor_for(self, spec: ModelSpec):
        fn = self._executors.get(spec.key) or self._executors.get(spec.cli) \
            or self._executor
        if fn is None:
            raise ExecutorError(f"実行器が未注入: {spec.key}")
        return fn

    def _limited_until(self, spec: ModelSpec, now: float) -> float | None:
        if self.pool is not None:
            until = self.pool.available_at(spec.key)
            if until is not None and until > now:
                return until
        if spec.limit_file:
            p = Path(spec.limit_file)
            if p.is_file():
                until = parse_time(p.read_text(encoding="utf-8").strip())
                if until is not None and until > now:
                    return until
        return None

    def run(self, prompt: str, *, task_kind: str = "operational_judgment",
            chain=None, crossing: bool = False, emergency: bool = False,
            cost_pct: float = 0.0, meta: dict | None = None,
            gate_action=None, external_effect: bool = False, approval_store=None,
            approval_token: str = "", gate_config=None) -> RouteOutcome:
        now = self._clock()
        # 事前確認は承認を消費しない。必須モデル不在・実行器なし・
        # ロック/予算不足で未実行のまま承認を失わないため、消費は
        # 実際に呼べる候補が確定した直前に1回だけ行う。
        allowed, gate_status, gate_result = peek_before_effect(
            gate_action, external_effect=external_effect, store=approval_store,
            token=approval_token, config=gate_config, now=now)
        if not allowed:
            held = RouteOutcome(status="held", task_kind=task_kind)
            held.hold_reason = (f"{gate_status}:{gate_result.reason}" if gate_result
                                else f"{gate_status}:gate_action required")
            return held
        order = tuple(chain) if chain else self.policy.chain_for(task_kind,
                                                                 crossing=crossing)
        required = self.policy.required_for(task_kind, crossing=crossing)
        outcome = RouteOutcome(status="failed", task_kind=task_kind)

        # 必須モデルを最初に解決する。経路に無い/未知なら下位を呼ばず保留。
        if required and (required not in order
                         or required not in self.policy.models):
            return self._hold(outcome,
                              f"required_model_not_in_chain:{required}")

        # 呼出前プリフライト: 未知・上限中・ロック/フロア(費用0でも)・
        # 実行器なしを除外する。必須が除外されたら代替せず保留。
        candidates: list[str] = []
        for key in order:
            spec = self.policy.models.get(key)
            if spec is None:
                outcome.attempts.append(Attempt(key, "", "error", "unknown_model"))
                if key == required:
                    return self._hold(outcome, f"required_model_unavailable:{key}")
                continue
            until = self._limited_until(spec, now)
            if until is not None:
                outcome.attempts.append(Attempt(key, spec.effort, "skipped_limited",
                                                "limit_not_expired", until))
                outcome.skipped.append(key)
                if key == required:
                    return self._hold(outcome, f"required_model_limited:{key}")
                continue
            if self.pool is not None:
                decision = self.pool.can_use(key, cost_pct=cost_pct,
                                             emergency=emergency, now=now)
                if not decision.allowed:
                    outcome.attempts.append(Attempt(key, spec.effort, "below_floor",
                                                    decision.reason))
                    outcome.skipped.append(key)
                    if key == required:
                        return self._hold(
                            outcome, f"required_model_unavailable:{key}")
                    continue
            try:
                self._executor_for(spec)
            except ExecutorError:
                outcome.attempts.append(Attempt(key, spec.effort, "error",
                                                "executor_missing"))
                outcome.skipped.append(key)
                if key == required:
                    return self._hold(outcome, f"required_model_unavailable:{key}")
                continue
            candidates.append(key)
        if required and required not in candidates:
            return self._hold(outcome, f"required_model_unavailable:{required}")
        if not candidates:
            return outcome  # 呼出0件・承認未消費のまま失敗

        # ここで初めて承認を1回消費する。
        allowed, gate_status, gate_result = check_before_effect(
            gate_action, external_effect=external_effect, store=approval_store,
            token=approval_token, config=gate_config, now=now, consume=True)
        if not allowed:
            return self._hold(
                outcome, f"{gate_status}:"
                f"{gate_result.reason if gate_result else 'gate_action required'}")

        for key in candidates:
            spec = self.policy.models[key]
            # 呼出直前に再確認（前段失敗の間に状態が変わり得る）
            if self.pool is not None:
                decision = self.pool.can_use(key, cost_pct=cost_pct,
                                             emergency=emergency, now=self._clock())
                if not decision.allowed:
                    outcome.attempts.append(Attempt(key, spec.effort, "below_floor",
                                                    decision.reason))
                    outcome.skipped.append(key)
                    if key == required:
                        return self._hold(
                            outcome, f"required_model_unavailable:{key}")
                    continue
            try:
                answer = self._executor_for(spec)(spec, prompt)
            except RateLimitError as exc:
                if self.pool is not None:
                    if self.pool.get(key) is None:
                        self.pool.upsert({"name": key})
                    self.pool.mark_limited(key, exc.until)
                outcome.attempts.append(Attempt(key, spec.effort, "rate_limited",
                                                str(exc), exc.until))
                outcome.skipped.append(key)
                if key == required:
                    return self._hold(outcome, f"required_model_limited:{key}")
                continue  # 待たず即次段へ
            except Exception as exc:  # ExecutorError 含む: 次段へ
                outcome.attempts.append(Attempt(key, spec.effort, "error",
                                                f"{type(exc).__name__}: {exc}"))
                if key == required:
                    return self._hold(outcome, f"required_model_error:{key}")
                continue
            # 成功
            outcome.status, outcome.answer = "ok", str(answer)
            outcome.used_model, outcome.effort = key, spec.effort
            outcome.attempts.append(Attempt(key, spec.effort, "ok"))
            if self.pool is not None and cost_pct:
                self.pool.consume(key, cost_pct=cost_pct, emergency=emergency)
            if self.transcripts is not None:
                outcome.transcript = self.transcripts.save(
                    prompt=prompt, answer=outcome.answer, task_kind=task_kind,
                    model_key=key, effort=spec.effort, meta=meta, ts=now)
            self._register_backlog(outcome, order, now)
            return outcome
        return outcome

    def _hold(self, outcome: RouteOutcome, reason: str) -> RouteOutcome:
        outcome.status, outcome.hold_reason = "held", reason
        return outcome

    def _register_backlog(self, outcome: RouteOutcome, order, now: float) -> None:
        """成功より上位で飛ばした分を再審バックログへ登録する。"""
        if self.backlog is None or not outcome.used_model:
            return
        used_idx = list(order).index(outcome.used_model)
        attempt_by_key = {a.model_key: a for a in outcome.attempts}
        for key in order[:used_idx]:
            if key not in outcome.skipped:
                continue
            attempt = attempt_by_key.get(key)
            entry = self.backlog.add(
                task_kind=outcome.task_kind, skipped_model=key,
                used_model=outcome.used_model,
                reason=attempt.outcome if attempt else "skipped",
                available_at=attempt.available_at if attempt else None,
                transcript_id=(outcome.transcript.record_id
                               if outcome.transcript else ""),
                ts=now)
            outcome.backlog_entry_ids.append(entry.entry_id)

    def due_rereviews(self, *, now: float | None = None):
        """解除済みで再審可能なバックログ (上位復活レビュー用)。"""
        if self.backlog is None:
            return []
        return self.backlog.pending(due_before=self._clock() if now is None else now)
