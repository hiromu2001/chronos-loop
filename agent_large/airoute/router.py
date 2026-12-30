"""AIR-01 設定駆動マルチAIルーター・判定連鎖器。

実行器 (executor) は注入式: executor(model_spec, prompt) -> str。
本モジュール自体は外部AIを呼ばない (課金・外部送信なし)。
判定連鎖は設定順 (既定 tier1→tier2→tier3)。上限時は待たず即次段へ進み、
飛ばした上位は再審バックログへ登録する。越境など必須モデル指定時は
下位で代替せず held として返す (安全ゲートは SAF トラックと二重に守る)。

実行器の呼出は共通ゲート (``execgate.ExecGate``) を必ず通す (P0-02)。
- 必須モデルがあれば、そのモデルだけを呼ぶ (別モデルの成功で終わらせない)。
- 承認 (gate_action) は実際の本文ダイジェストとモデルに束縛され、承認された
  モデル以外へは代替しない。承認の消費は呼出の直前に1回だけ。
- 代替してよいのは「未送信が確実な拒否」(上限・NotSent) だけ。それ以外の例外は
  送信後かもしれないため結果不明として保留し、再送・代替しない (P0-04)。
  例外の文字列は保存せず、型名だけを attempts に残す。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from ..safety.enforce import peek_before_effect
from .adapters import NotSent, RateLimited, safe_reason_code
from .config import ConfigError, ModelSpec, RoutingPolicy, load_policy
from ..safety import exthold
from .execgate import (ExecGate, ExecutionRequest, body_digest, capability_of,
                       spec_digest)
from .resources import ResourcePool, parse_time
from .store import RereviewBacklog, TranscriptRecord, TranscriptStore


class RateLimitError(RateLimited):
    """実行器が上限到達を通知する例外。until は解除予定 (epoch/ISO)。

    処理されなかったと確認できる拒否なので、次段へ代替してよい。"""

    def __init__(self, message: str = "rate_limited", *, until=None):
        super().__init__("limited", sent=False, message=message)
        self.until = parse_time(until)


class ExecutorError(Exception):
    """実行器の汎用エラー。送信後かもしれないため結果不明として扱い、
    次段へ代替しない (P0-04)。未送信が確実な失敗は ``NotSentError`` を使う。"""


NotSentError = NotSent  # 未送信が確実な失敗 (代替してよい)


@dataclass
class Attempt:
    model_key: str
    effort: str
    outcome: str            # ok / skipped_limited / rate_limited / error / below_floor / unknown_result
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
                 clock=time.time, killswitch=None, journal=None,
                 user_id: str = "", domain: str = "", skill: str = ""):
        self.policy: RoutingPolicy = load_policy(policy)
        self._executor = executor
        self._executors = dict(executors or {})
        self.pool = pool
        self.transcripts = transcript_store
        self.backlog = backlog
        self._clock = clock
        self.killswitch = killswitch
        self.journal = journal
        self.user_id = str(user_id or "")
        # 停止対象 (分野・スキル)。呼出ごとに run(domain=, skill=) で上書きでき、
        # 停止設定があるのに分野を解決できない実行は保留する (Astra第5回)。
        self.domain = str(domain or "")
        self.skill = str(skill or "")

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
            until = self.pool.available_at(self._quota_key(spec))
            if until is not None and until > now:
                return until
        if spec.limit_file:
            p = Path(spec.limit_file)
            if p.is_file():
                until = parse_time(p.read_text(encoding="utf-8").strip())
                if until is not None and until > now:
                    return until
        return None

    @staticmethod
    def _quota_key(spec: ModelSpec) -> str:
        """利用枠の管理単位。共有契約 (quota_group) があればそれ、無ければモデル。"""
        return getattr(spec, "quota_group", "") or spec.key

    def run(self, prompt: str, *, task_kind: str = "operational_judgment",
            chain=None, crossing: bool = False, emergency: bool = False,
            cost_pct: float = 0.0, meta: dict | None = None,
            gate_action=None, external_effect: bool = False, approval_store=None,
            approval_token: str = "", gate_config=None,
            operation_id: str | None = None, domain: str | None = None,
            skill: str | None = None) -> RouteOutcome:
        now = self._clock()
        # 事前確認は承認を消費しない。必須モデル不在・実行器なし・
        # ロック/予算不足で未実行のまま承認を失わないため、消費は
        # 共通ゲートが実行器の呼出直前に1回だけ行う。
        allowed, gate_status, gate_result = peek_before_effect(
            gate_action, external_effect=external_effect, store=approval_store,
            token=approval_token, config=gate_config, now=now)
        if not allowed:
            held = RouteOutcome(status="held", task_kind=task_kind)
            held.hold_reason = (f"{gate_status}:{gate_result.reason}" if gate_result
                                else f"{gate_status}:gate_action required")
            return held
        outcome = RouteOutcome(status="failed", task_kind=task_kind)
        try:
            # 明示的な chain でも、未定義の工程を通常検査から外さない (P0-02)。
            policy_order = self.policy.chain_for(task_kind, crossing=crossing)
        except ConfigError:
            return self._hold(outcome, f"task_kind_undefined:{task_kind}")
        order = tuple(chain) if chain else policy_order
        if chain and any(k not in policy_order for k in order):
            return self._hold(outcome, "chain_not_in_policy")
        required = self.policy.required_for(task_kind, crossing=crossing)

        # 必須モデルを最初に解決する。経路に無い/未知なら下位を呼ばず保留。
        if required and (required not in order
                         or required not in self.policy.models):
            return self._hold(outcome,
                              f"required_model_not_in_chain:{required}")
        # 必須モデルがあるときは、それ以外のモデルを呼ばない
        # (先に並んだ別モデルの成功で終わらせない)。
        if required:
            order_to_try = (required,)
        elif gate_action is not None:
            # 承認は特定のモデルに束縛される。それ以外へ代替しない。
            approved = (gate_action.get("model")
                        if isinstance(gate_action, dict) else None)
            if approved not in order:
                return self._hold(outcome,
                                  f"approval_model_not_in_chain:{approved}")
            order_to_try = (approved,)
        else:
            order_to_try = order

        # 呼出前プリフライト: 未知・上限中・ロック/フロア(費用0でも)・
        # 実行器なしを除外する。必須が除外されたら代替せず保留。
        candidates: list[str] = []
        for key in order_to_try:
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
                decision = self.pool.can_use(self._quota_key(spec),
                                             cost_pct=cost_pct,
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

        # 外部へ送り得る実行は、承認 (gate_action)・安定した業務操作ID・
        # 永続ジャーナルが必須 (P0-02 / P0-04)。
        # 実行ごとに新しいIDを振ると、再実行・再送を見分けられない。
        external_run = external_effect or gate_action is not None or any(
            capability_of(self._executor_for(self.policy.models[k])) is not False
            for k in candidates)
        if external_run and exthold.external_held():
            # 公開版は外部実行をコード上で保留する (Astra第5回 C-1)。利用枠の
            # 予約・ジャーナル・承認の消費・実行器の呼出のどれにも進まない。
            return self._hold(outcome, exthold.HOLD_REASON)
        if external_run:
            if gate_action is None:
                return self._hold(outcome, "gate_required")
            if not operation_id:
                return self._hold(outcome, "operation_id_required")
            if self.journal is None:
                return self._hold(outcome, "journal_required")
        op_base = str(operation_id) if operation_id else f"auto-{uuid.uuid4().hex}"
        gate = ExecGate(killswitch=self.killswitch, journal=self.journal,
                        approval_store=approval_store, gate_config=gate_config,
                        clock=self._clock,
                        domain=self.domain if domain is None else str(domain),
                        skill=self.skill if skill is None else str(skill),
                        require_stop_target=self.killswitch is not None)
        data_class = self._data_class(gate_action, meta)
        for key in candidates:
            spec = self.policy.models[key]
            # 呼出直前に予約（ロック・上限は費用0でも確認。結果不明は維持）
            reservation = None
            if self.pool is not None:
                qkey = self._quota_key(spec)
                if hasattr(self.pool, "reserve"):
                    reservation = self.pool.reserve(
                        qkey, cost_pct=cost_pct, emergency=emergency)
                    if reservation is None:
                        decision = self.pool.can_use(
                            qkey, cost_pct=cost_pct, emergency=emergency,
                            now=self._clock())
                        outcome.attempts.append(Attempt(
                            key, spec.effort, "below_floor", decision.reason))
                        outcome.skipped.append(key)
                        if key == required:
                            return self._hold(
                                outcome, f"required_model_unavailable:{key}")
                        continue
                else:
                    decision = self.pool.can_use(
                        qkey, cost_pct=cost_pct, emergency=emergency,
                        now=self._clock())
                    if not decision.allowed:
                        outcome.attempts.append(Attempt(
                            key, spec.effort, "below_floor", decision.reason))
                        outcome.skipped.append(key)
                        if key == required:
                            return self._hold(
                                outcome, f"required_model_unavailable:{key}")
                        continue
            request = self._request(prompt, key, spec, task_kind,
                                    f"{op_base}:{key}", data_class, cost_pct)
            res = gate.run(request, self._executor_for(spec), spec, prompt,
                           gate_action=gate_action, approval_token=approval_token,
                           external_effect=external_effect,
                           exclusive_prefix=f"{op_base}:")
            if res.kind == "blocked":
                if reservation is not None:
                    self.pool.release(reservation)
                # 承認・停止・要求の不一致は、ほかのモデルへ流しても解決しない
                return self._hold(outcome, res.reason)
            if res.kind == "unknown":
                # 送信後かもしれない。予約は維持し、再送・代替しない (型名だけ残す)
                outcome.attempts.append(Attempt(
                    key, spec.effort, "unknown_result", res.error_type or ""))
                outcome.skipped.append(key)
                return self._hold(outcome, f"unknown_result:{key}")
            if res.kind == "not_sent":
                if reservation is not None:
                    self.pool.release(reservation)
                if res.reason == "limited":
                    if self.pool is not None:
                        pool_key = self._quota_key(spec)
                        if self.pool.get(pool_key) is None:
                            self.pool.upsert({"name": pool_key})
                        self.pool.mark_limited(pool_key, parse_time(res.until))
                    outcome.attempts.append(Attempt(
                        key, spec.effort, "rate_limited", "limited",
                        parse_time(res.until)))
                else:
                    outcome.attempts.append(Attempt(
                        key, spec.effort, "error",
                        safe_reason_code(res.reason, "unavailable")))
                outcome.skipped.append(key)
                if key == required:
                    kind = "limited" if res.reason == "limited" else "error"
                    return self._hold(outcome, f"required_model_{kind}:{key}")
                continue  # 未送信が確実なので待たず即次段へ
            # 成功 (予約を確定消費として閉じる。二重消費しない)
            if reservation is not None and hasattr(self.pool, "settle"):
                self.pool.settle(reservation)
            elif self.pool is not None and cost_pct and reservation is None:
                self.pool.consume(self._quota_key(spec), cost_pct=cost_pct,
                                  emergency=emergency)
            outcome.status, outcome.answer = "ok", str(res.answer)
            outcome.used_model, outcome.effort = key, spec.effort
            outcome.attempts.append(Attempt(key, spec.effort, "ok"))
            if self.transcripts is not None:
                outcome.transcript = self.transcripts.save(
                    prompt=prompt, answer=outcome.answer, task_kind=task_kind,
                    model_key=key, effort=spec.effort, meta=meta, ts=now)
            self._register_backlog(outcome, order, now)
            return outcome
        return outcome

    @staticmethod
    def _data_class(gate_action, meta) -> str:
        if isinstance(gate_action, dict) and gate_action.get("data_tags"):
            return ",".join(sorted(str(t) for t in gate_action["data_tags"]))
        if meta and meta.get("data_class"):
            return str(meta["data_class"])
        return "general"

    def _request(self, prompt: str, key: str, spec: ModelSpec, task_kind: str,
                 operation_id: str, data_class: str,
                 cost_pct: float) -> ExecutionRequest:
        return ExecutionRequest(
            user_id=self.user_id, stage=task_kind, operation_id=operation_id,
            connection=spec.cli or key, model=key, effort=spec.effort,
            body_sha256=body_digest(prompt), data_class=data_class,
            cost_condition="free" if not cost_pct else f"cost_pct:{cost_pct}",
            spec_sha256=spec_digest(spec))

    def approval_request(self, prompt: str, model_key: str, *,
                         task_kind: str = "operational_judgment",
                         operation_id: str, gate_action=None,
                         meta: dict | None = None,
                         cost_pct: float = 0.0) -> ExecutionRequest:
        """この Router が実行時に作る実行要求と同じものを返す。

        承認は ``bind_request(action, router.approval_request(...))`` を
        ``issue_for_action`` で発行する。実行時の全項目 (本人・工程・操作ID・
        接続・モデル・思考量・本文・データ分類・費用条件・実モデル設定) に束縛される。"""
        spec = self.policy.models[model_key]
        return self._request(prompt, model_key, spec, task_kind,
                             f"{operation_id}:{model_key}",
                             self._data_class(gate_action, meta), cost_pct)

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
