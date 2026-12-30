"""接続アダプター登録簿 (Chronos Loop モデル選択設計 §5・§6-2)。

本モジュール自体は外部AIの探索・通信・インストールを一切行わない。
- ``plan_prepare`` は登録済みの導入計画を返すだけ (計画のみ)。
- ``verify`` は注入された ``verify_fn`` があるときだけそれを呼び、
  結果を runtime dict に正規化する。未登録・未注入は ``unverified``。
- 実行器 (executor) も注入式で、ここでは保持と結果分類だけを行う。

送信前後を識別できるよう、例外は2系統に分ける:
- ``DefinitiveUnavailable``: 未送信 (sent=False) が確実な利用不能。
  代替 (fallback) してよい。
- ``UnknownResultError``: 送信後の結果不明。代替・再送してはいけない。
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, Callable

# runtime 状態名 (設計 §5)
RUNTIME_STATUSES = (
    "unverified", "needs_install", "needs_auth", "unsupported",
    "ready", "limited", "pending_host", "unknown_result",
    # 既存CLI検出の状態 (discovery.py)。検出だけでは実行可能にならない
    "not_probed", "detected", "not_found", "untrusted_location", "changed",
)

# 許可・検出まわりの理由コード
REASON_CODES = (
    "not_selected", "probe_not_approved", "auth_check_not_approved",
    "send_not_approved", "binary_changed", "request_expired",
    "nothing_selected",
)


# 理由コードの許可リスト (P0-04)。実行器が返す任意文字列は attempts・ジャーナルへ
# そのまま残さず、ここにない値は定型コードに変換する。
ALLOWED_REASON_CODES = frozenset({
    "unavailable", "not_sent", "limited", "rate_limited", "unknown_result",
    "unspecified", "executor_missing", "disabled", "gate_required",
    "billing_unknown", "billing_metered_not_allowed", "muse_only",
    "send_not_approved", "binary_changed", "identity_unknown",
    "vm_generation_changed", "needs_auth", "auth_expired", "needs_install",
    "unsupported", "unverified", "verify_failed", "not_probed",
    "journal_required", "journal_unavailable", "operation_already_completed",
    "quota_exhausted", "quota_unknown", "auth_rejected", "stopped",
    "unsupported_effort", "stop_state_unreadable", "approval_not_consumed",
    "request_incomplete", "request_body_mismatch", "request_spec_mismatch",
    "approval_binding_missing", "approval_binding_incomplete",
    "gate_denied", "gate_hold", "unknown_result_unresolved",
    "journal_state_invalid", "operation_id_required",
    "input_digest_mismatch", "earlier_stage_pending",
    "earlier_stage_unresolved", "earlier_stage_incomplete",
    "request_superseded", "request_spec_incomplete", "connection_unbound",
    "consent_unverifiable", "consent_not_verified",
    # 公開版の保留・遅延結果・未登録理由 (Astra第5回)
    "external_execution_held", "reason_unregistered",
    "stale_parent_late_result", "stage_state_unreadable",
    "stage_in_progress", "stage_lock_unavailable",
    *REASON_CODES, *RUNTIME_STATUSES,
})


def safe_reason_code(code: Any, default: str = "unspecified") -> str:
    """理由コードを許可リストに正規化する。未知の値・長い文字列は定型にする。

    ``prefix:detail`` 形式は、prefix が許可リストにあっても後ろに任意文字列
    (例外本文や機密値) を通さない (P0-04 / Opus 軽指摘)。``prefix`` だけを返す。
    """
    text = str(code or "").strip()
    if not text:
        return default
    if text in ALLOWED_REASON_CODES:
        return text
    if ":" in text:
        head = text.split(":", 1)[0]
        if head in ALLOWED_REASON_CODES:
            return head
    return default


@dataclass
class ExecutorResult:
    """実行器の結果。sent/unknown で代替可否を判定できるようにする。

    ``sent`` は「何も送っていない」と実行器が明示するとき False を渡す。
    未指定 (None) や True は送信済みかもしれないとして扱い、代替しない。"""

    status: str = "ok"          # ok / held / failed / unavailable / unknown_result
    answer: str = ""
    reason_code: str = ""
    sent: bool | None = None    # 外部へ送信した (かもしれない) か。None=不明
    unknown: bool = False       # 送信後の結果が不明か

    @property
    def ok(self) -> bool:
        return self.status == "ok" and not self.unknown \
            and isinstance(self.answer, str)


class DefinitiveUnavailable(Exception):
    """未送信が確実な利用不能 (上限拒否・未接続など)。代替可。"""

    def __init__(self, reason_code: str = "unavailable", *, sent: bool = False,
                 message: str | None = None):
        raw = str(reason_code or "").strip()
        # 元の理由コードを保持する。許可リストにない値は ``reason_code`` を従来どおり
        # "unavailable" (互換) にするが、``reason_registered=False`` で区別し、
        # ExecGate が戻り値経由と同じく reason_unregistered として代替禁止に
        # 分類する (Opus第6回事前監査 OPUS6-C5)。
        self.original_reason_code = raw[:64]
        self.reason_registered = (not raw) or safe_reason_code(raw, "") != ""
        self.reason_code = safe_reason_code(reason_code, "unavailable")
        self.sent = bool(sent)
        self.unknown = False
        super().__init__(message or self.reason_code)


class RateLimited(DefinitiveUnavailable):
    """上限到達。処理されなかったと確認できる拒否として代替可。"""

    def __init__(self, reason_code: str = "limited", *, sent: bool = False,
                 until: Any = None, message: str | None = None):
        self.until = until
        super().__init__(reason_code or "limited", sent=sent, message=message)
        if not self.reason_registered:
            # 上限到達というクラス自身の分類を使う (自由文は理由にしない)
            self.reason_code, self.reason_registered = "limited", True


class NotSent(DefinitiveUnavailable):
    """実行器が「何も送っていない」と確定して返す失敗 (事前検査の失敗など)。

    これ以外の例外は、送信後かもしれないとして結果不明に倒す (P0-04)。"""

    def __init__(self, reason_code: str = "not_sent", *,
                 message: str | None = None):
        super().__init__(reason_code, sent=False, message=message)
        if not self.reason_registered:
            # 「何も送っていない」というクラス自身の確定を使う (自由文は理由にしない)
            self.reason_code, self.reason_registered = "not_sent", True


# 別名 (呼び出し側の好みに合わせる)
RateLimitUnavailable = RateLimited
LimitedUnavailable = RateLimited


class UnknownResultError(Exception):
    """送信後の結果が不明 (タイムアウト等)。代替・再送は禁止。"""

    def __init__(self, reason_code: str = "unknown_result", *, sent: bool = True,
                 message: str | None = None):
        self.reason_code = safe_reason_code(reason_code, "unknown_result")
        self.sent = bool(sent)
        self.unknown = True
        super().__init__(message or self.reason_code)


@dataclass
class AdapterEntry:
    adapter_id: str
    executor: Callable | None = None
    supported_efforts: tuple[str, ...] | None = None  # None = 未申告 (判定しない)
    install_plan: Any = None
    verify_fn: Callable | None = None
    family: str | None = None                 # chatgpt / claude / google / other
    executables: tuple[str, ...] = ()         # 既知の実行ファイル名 (検出用)
    # 読み取り専用の状態確認。記録済み realpath を受け取り状態を返す。
    # ログイン・インストール・更新はここでも行わない。
    status_probe: Callable | None = None


# --- profile dict の読み取り (profile.py と疎結合にするための最小ヘルパー) ---

def _profile_dict(profile: Any) -> dict:
    return profile if isinstance(profile, dict) else {}


def _connections(profile: Any) -> dict:
    conns = _profile_dict(profile).get("connections")
    return conns if isinstance(conns, dict) else {}


def _candidates(profile: Any) -> dict:
    cands = _profile_dict(profile).get("candidates")
    return cands if isinstance(cands, dict) else {}


def _roles(profile: Any) -> dict:
    roles = _profile_dict(profile).get("roles")
    return roles if isinstance(roles, dict) else {}


def _connection_adapter(conn: Any, connection_id: str) -> str:
    if isinstance(conn, str):
        return conn
    if isinstance(conn, dict):
        return str(conn.get("adapter") or connection_id)
    return connection_id


def _connection_billing(conn: Any) -> str:
    if isinstance(conn, dict):
        return str(conn.get("billing") or "unknown")
    return "unknown"


def _candidates_for_connection(profile: Any, connection_id: str) -> list[str]:
    out = []
    for cand_id, cand in _candidates(profile).items():
        if isinstance(cand, dict) and str(cand.get("connection") or "") == connection_id:
            out.append(str(cand_id))
    return out


def _requested_efforts(profile: Any, candidate_ids: list[str]) -> list[str]:
    """候補を使う工程 (代替先含む) が要求する思考量の一覧。"""
    wanted = set(candidate_ids)
    efforts: list[str] = []

    def add(target: Any, effort: Any) -> None:
        if str(target or "") in wanted and effort:
            e = str(effort)
            if e not in efforts:
                efforts.append(e)

    for cfg in _roles(profile).values():
        if not isinstance(cfg, dict):
            continue
        add(cfg.get("target"), cfg.get("effort"))
        for alt in cfg.get("alternatives") or ():
            if isinstance(alt, dict):
                add(alt.get("target"), alt.get("effort"))
            elif isinstance(alt, str):
                add(alt, None)
    return efforts


def _hold_reason() -> str:
    from ..safety import exthold
    return exthold.HOLD_REASON


def _held_callable(fn: Callable) -> bool:
    """この関数は公開版の保留で呼べないか。信頼登録 (mark_local) 済みのローカル
    処理だけ保留の対象外。宣言なし・外部は保留中に呼ばない。"""
    from ..safety import exthold
    if not exthold.external_held():
        return False
    from .execgate import capability_of
    return capability_of(fn) is not False


def _normalize_steps(install_plan: Any) -> list:
    if install_plan is None:
        return []
    if isinstance(install_plan, dict):
        steps = install_plan.get("steps")
        return list(steps) if isinstance(steps, (list, tuple)) else [install_plan]
    if isinstance(install_plan, (list, tuple)):
        return list(install_plan)
    return [install_plan]


def _call_with_arity(fn: Callable, *args: Any) -> Any:
    """注入関数の受け取る引数数に合わせて呼ぶ (末尾から削る)。"""
    try:
        params = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        variadic = any(p.kind == p.VAR_POSITIONAL
                       for p in inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return fn(*args)
    if variadic:
        return fn(*args)
    return fn(*args[:len(params)])


class AdapterRegistry:
    """adapter_id ごとの実行器・対応思考量・導入計画・照合関数を保持する。"""

    def __init__(self) -> None:
        self._entries: dict[str, AdapterEntry] = {}

    # --- 登録・参照 -------------------------------------------------------
    def register(self, adapter_id: str, executor: Callable | None = None, *,
                 supported_efforts=None, install_plan: Any = None,
                 verify_fn: Callable | None = None,
                 family: str | None = None, executables=(),
                 status_probe: Callable | None = None) -> AdapterEntry:
        efforts = None
        if supported_efforts is not None:
            efforts = tuple(str(e) for e in supported_efforts)
        entry = AdapterEntry(adapter_id=str(adapter_id), executor=executor,
                             supported_efforts=efforts,
                             install_plan=install_plan, verify_fn=verify_fn,
                             family=family,
                             executables=tuple(str(e) for e in executables),
                             status_probe=status_probe)
        self._entries[entry.adapter_id] = entry
        return entry

    def get(self, adapter_id: str) -> AdapterEntry | None:
        return self._entries.get(str(adapter_id))

    def __contains__(self, adapter_id: object) -> bool:
        return str(adapter_id) in self._entries

    def ids(self) -> list[str]:
        return list(self._entries)

    def executor_for(self, adapter_id: str) -> Callable | None:
        entry = self.get(adapter_id)
        return entry.executor if entry else None

    # --- 準備計画 (計画のみ。探索・通信・導入はしない) -------------------
    def plan_prepare(self, connection_id: str, profile: Any) -> dict:
        connection_id = str(connection_id)
        conns = _connections(profile)
        if connection_id not in conns:
            return {
                "status": "unsupported", "reason_code": "unknown_connection",
                "supported": False, "connection_id": connection_id,
                "adapter": None, "billing": None, "steps": [],
                "install_plan": None, "candidates": [],
                "supported_efforts": None, "requested_efforts": [],
                "unsupported_efforts": [], "plan_only": True,
                "next_actions": ["choose_connection"],
            }
        conn = conns[connection_id]
        adapter_id = _connection_adapter(conn, connection_id)
        billing = _connection_billing(conn)
        candidate_ids = _candidates_for_connection(profile, connection_id)
        requested = _requested_efforts(profile, candidate_ids)
        entry = self.get(adapter_id)
        if entry is None:
            return {
                "status": "unsupported", "reason_code": "adapter_unsupported",
                "supported": False, "connection_id": connection_id,
                "adapter": adapter_id, "billing": billing, "steps": [],
                "install_plan": None, "candidates": candidate_ids,
                "supported_efforts": None, "requested_efforts": requested,
                "unsupported_efforts": [], "plan_only": True,
                "next_actions": ["choose_supported_connection"],
            }
        install_plan = entry.install_plan
        if callable(install_plan):
            if _held_callable(install_plan):
                # 公開版は外部由来の関数を保留中は呼ばない (Astra第6回前監査
                # P0-2)。計画の工場関数も外部コード (登録者定義) なので0回。
                return {
                    "status": "held", "reason_code": _hold_reason(),
                    "supported": False, "connection_id": connection_id,
                    "adapter": adapter_id, "billing": billing, "steps": [],
                    "install_plan": None, "candidates": candidate_ids,
                    "supported_efforts": None, "requested_efforts": requested,
                    "unsupported_efforts": [], "plan_only": True,
                    "next_actions": [
                        "external_execution_is_held_in_this_release"],
                }
            # 計画を返す工場関数としてだけ呼ぶ (探索・通信は計画側の責務外)。
            install_plan = _call_with_arity(install_plan, connection_id, profile)
        steps = _normalize_steps(install_plan)
        unsupported_efforts: list[str] = []
        if entry.supported_efforts is not None:
            unsupported_efforts = [e for e in requested
                                   if e not in entry.supported_efforts]
        if unsupported_efforts:
            status, reason_code, supported = "unsupported", "unsupported_effort", False
            next_actions = ["choose_supported_effort"]
        else:
            status, reason_code, supported = "planned", "", True
            next_actions = ["approve_prepare"] if steps else ["verify"]
        return {
            "status": status, "reason_code": reason_code, "supported": supported,
            "connection_id": connection_id, "adapter": adapter_id,
            "billing": billing, "steps": steps, "install_plan": install_plan,
            "candidates": candidate_ids,
            "supported_efforts": (list(entry.supported_efforts)
                                  if entry.supported_efforts is not None else None),
            "requested_efforts": requested,
            "unsupported_efforts": unsupported_efforts,
            "needs_install": bool(steps),
            "plan_only": True, "next_actions": next_actions,
        }

    # --- 照合 (verify_fn 注入時のみ呼ぶ) ----------------------------------
    def verify(self, connection_id: str, profile: Any,
               runtime_store: Any = None, *,
               discovery_entry: dict | None = None) -> dict:
        """接続・モデル・思考量の照合結果を runtime dict にして返す。

        未登録アダプター / verify_fn 未注入では何も呼ばず ``unverified``。
        ``runtime_store`` が dict なら候補ID→状態を書き込む
        (workflow の runtime としてそのまま使える形)。
        """
        connection_id = str(connection_id)
        conns = _connections(profile)
        conn = conns.get(connection_id)
        adapter_id = _connection_adapter(conn, connection_id) if conn is not None else None
        candidate_ids = _candidates_for_connection(profile, connection_id)
        entry = self.get(adapter_id) if adapter_id else None

        status, reason_code, extra = "unverified", "unverified", {}
        requested = _requested_efforts(profile, candidate_ids)
        efforts_unsupported = (
            entry is not None and entry.supported_efforts is not None
            and any(e not in entry.supported_efforts for e in requested))
        if entry is not None and (
                (entry.status_probe is not None
                 and _held_callable(entry.status_probe))
                or (entry.status_probe is None and entry.verify_fn is not None
                    and _held_callable(entry.verify_fn))):
            # 公開版は外部接続の状態確認 (実バイナリ起動・通信を想定する
            # status_probe / verify_fn) をコード上で保留する。CLI の verify と
            # 公開API を対称にする (Astra第6回前監査 P0-2)。関数は0回。
            status, reason_code = "unverified", _hold_reason()
        elif entry is not None and entry.status_probe is not None:
            # 状態確認は記録済みの realpath でだけ起動する (PATH は引き直さない)。
            # 同一性照合と auth_check 許可の確認は呼び出し側 (入口) の責務。
            realpath = (discovery_entry or {}).get("realpath")
            if efforts_unsupported:
                # status_probe 経路でも接続固有の思考量を検証する (P0-03)
                status, reason_code = "unsupported", "unsupported_effort"
            elif not realpath:
                status, reason_code = "not_probed", "not_probed"
            else:
                try:
                    raw = _call_with_arity(entry.status_probe, realpath,
                                           connection_id, profile)
                except DefinitiveUnavailable as exc:
                    status = exc.reason_code if exc.reason_code in RUNTIME_STATUSES \
                        else "unverified"
                    reason_code = exc.reason_code
                except UnknownResultError:
                    status, reason_code = "unknown_result", "unknown_result"
                except Exception:
                    status, reason_code = "unverified", "verify_failed"
                else:
                    status, reason_code, extra = _normalize_verify_result(raw)
        elif entry is not None and entry.verify_fn is not None:
            if efforts_unsupported:
                status, reason_code = "unsupported", "unsupported_effort"
            else:
                try:
                    raw = _call_with_arity(entry.verify_fn, connection_id, profile)
                except DefinitiveUnavailable as exc:
                    status = exc.reason_code if exc.reason_code in RUNTIME_STATUSES \
                        else "unverified"
                    reason_code = exc.reason_code
                except UnknownResultError:
                    status, reason_code = "unknown_result", "unknown_result"
                except Exception:
                    # 例外の生出力は残さない (設計 §6 プライバシー)。
                    status, reason_code = "unverified", "verify_failed"
                else:
                    status, reason_code, extra = _normalize_verify_result(raw)

        # P0-03: 接続単位の ready を候補へ配布しない。各候補は既定 unverified で、
        # 候補別に明示的な確認成功が返り、かつ接続確認も ready のときだけ ready。
        runtime = {cand_id: (status if status != "ready" else "unverified")
                   for cand_id in candidate_ids}
        per_candidate = extra.pop("candidates", None)
        candidate_sessions: dict = {}
        if isinstance(per_candidate, dict):
            for cand_id, cand_status in per_candidate.items():
                # 確認対象の接続に属する候補だけ。範囲外の応答は無視する (P0-03)
                if str(cand_id) not in runtime:
                    continue
                resolved = _status_of(cand_status, "unverified")
                if resolved == "ready" and status != "ready":
                    resolved = "unverified"
                runtime[str(cand_id)] = resolved
                # 候補別の認証セッションを落とさない (Astra第5回 C-1)。状態の
                # 文字列へ変換すると保存側がセッションを空にして、失効後も ready が
                # 残り得る。候補別に保持して runtime へ詳細形式で渡す。
                if isinstance(cand_status, dict) \
                        and isinstance(cand_status.get("auth_session"), str) \
                        and cand_status["auth_session"]:
                    candidate_sessions[str(cand_id)] = \
                        cand_status["auth_session"]
        runtime_detail = {
            cid: ({"status": st, "auth_session": candidate_sessions[cid]}
                  if cid in candidate_sessions else st)
            for cid, st in runtime.items()}
        result = {
            "connection_id": connection_id, "adapter": adapter_id,
            "status": status, "reason_code": reason_code,
            "verified": status == "ready",
            "candidates": runtime, "runtime": runtime_detail,
            **extra,
        }
        if isinstance(runtime_store, dict):
            runtime_store.update(runtime)
        elif runtime_store is not None and hasattr(runtime_store, "update"):
            runtime_store.update(runtime)
        return result

    # --- 実行 (注入 executor の結果分類のみ) ------------------------------
    def execute(self, adapter_id: str, spec: dict, prompt: str, *,
                gate=None, request=None, gate_action=None,
                approval_token: str = "", preflight=None,
                profile=None, consent=None) -> ExecutorResult:
        """アダプターの実行器を呼ぶ。共通ゲート (ExecGate) 経由が既定 (P0-02)。

        ゲート未指定で呼べるのは、ローカル処理と宣言した実行器 (mark_local)
        だけ。宣言なし・外部の実行器は、ゲート・承認がなければ実行0回で保留。"""
        from .execgate import (ExecGate, ExecutionRequest, body_digest,
                               capability_of)
        entry = self.get(adapter_id)
        if entry is None or entry.executor is None:
            return ExecutorResult(status="held", reason_code="executor_missing",
                                  sent=False)
        local = capability_of(entry.executor) is False
        from ..safety import exthold
        if not local and exthold.external_held():
            # 公開版は外部実行をコード上で保留する (Astra第5回 C-1)
            return ExecutorResult(status="held",
                                  reason_code=exthold.HOLD_REASON, sent=False)
        if gate is None:
            if not local:
                return ExecutorResult(status="held",
                                      reason_code="gate_required", sent=False)
            gate = ExecGate()
        if not local:
            # 外部へ送る実行器は、要求の接続がこのアダプターのものだと
            # 設定 (profile) か許可照合器 (consent) で確認できる場合だけ実行する。
            # 接続ID・モデルの欠落で照合を省略させない (P0-02)。
            spec_d0 = spec if isinstance(spec, dict) else {}
            conn_id = str((request.connection if request is not None
                           else spec_d0.get("connection")) or "")
            model_id = str((request.model if request is not None
                            else spec_d0.get("model")) or "")
            if not conn_id or not model_id:
                return ExecutorResult(status="held",
                                      reason_code="request_spec_incomplete",
                                      sent=False)
            if profile is not None:
                conn = _connections(profile).get(conn_id)
                if conn is None or _connection_adapter(conn, conn_id) \
                        != str(adapter_id):
                    return ExecutorResult(status="held",
                                          reason_code="request_spec_mismatch",
                                          sent=False)
            elif consent is None:
                return ExecutorResult(status="held",
                                      reason_code="connection_unbound",
                                      sent=False)
        if request is None:
            spec_d = spec if isinstance(spec, dict) else {}
            request = ExecutionRequest(
                user_id=str(spec_d.get("user_id") or ""),
                stage=str(spec_d.get("stage_id") or spec_d.get("role")
                          or "adapter"),
                operation_id=str(spec_d.get("operation_id")
                                 or f"adapter:{adapter_id}:{body_digest(prompt)}"),
                connection=str(spec_d.get("connection") or adapter_id),
                model=str(spec_d.get("model") or adapter_id),
                effort=spec_d.get("effort"), body_sha256=body_digest(prompt))
        else:
            import dataclasses as _dc
            if _dc.is_dataclass(spec) and not isinstance(spec, type):
                spec_d = _dc.asdict(spec)
            else:
                spec_d = spec if isinstance(spec, dict) else {}
            for name in ("model", "connection", "effort", "user_id",
                         "operation_id"):
                if name in spec_d and spec_d[name] is not None \
                        and spec_d[name] != getattr(request, name):
                    # 外から渡された要求が実際の spec と食い違う (P0-02)
                    return ExecutorResult(status="held",
                                          reason_code="request_spec_mismatch",
                                          sent=False)
            if "stage" in spec_d and spec_d["stage"] is not None \
                    and spec_d["stage"] != request.stage:
                return ExecutorResult(status="held",
                                      reason_code="request_spec_mismatch",
                                      sent=False)
            if "stage_id" in spec_d and spec_d["stage_id"] is not None \
                    and spec_d["stage_id"] != request.stage:
                return ExecutorResult(status="held",
                                      reason_code="request_spec_mismatch",
                                      sent=False)
        res = gate.run(request, entry.executor, spec, prompt,
                       gate_action=gate_action, approval_token=approval_token,
                       preflight=preflight, consent_verifier=consent,
                       adapter_id=str(adapter_id))
        if res.kind == "ok":
            return ExecutorResult(status="ok", answer=str(res.answer or ""),
                                  sent=True)
        if res.kind == "unknown":
            return ExecutorResult(status="unknown_result",
                                  reason_code=res.reason or "unknown_result",
                                  sent=True, unknown=True)
        if res.kind == "not_sent":
            return ExecutorResult(status="unavailable",
                                  reason_code=res.reason, sent=False)
        return ExecutorResult(status="held", reason_code=res.reason, sent=False)


def _status_of(value: Any, default: str = "unverified") -> str:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, dict) and isinstance(value.get("status"), str) \
            and value.get("status"):
        return value["status"]
    if value is True:
        return "ready"
    return default


def _normalize_verify_result(raw: Any) -> tuple[str, str, dict]:
    if raw is True:
        return "ready", "", {}
    if raw is False or raw is None:
        return "unverified", "unverified", {}
    if isinstance(raw, str):
        return raw, ("" if raw == "ready" else raw), {}
    if isinstance(raw, ExecutorResult):
        status = "ready" if raw.ok else (raw.status or "unverified")
        return status, raw.reason_code, {}
    if isinstance(raw, dict):
        extra = {k: v for k, v in raw.items()
                 if k not in ("status", "reason_code", "connection_id",
                              "adapter", "verified", "runtime")}
        status = _status_of(raw, "unverified")
        return status, str(raw.get("reason_code") or
                           ("" if status == "ready" else status)), extra
    return "unverified", "unverified", {}


_OK_STATUSES = ("ok",)
_UNKNOWN_STATUSES = ("unknown_result", "unknown")
# 未送信が確実と明示できる状態だけ。それ以外の未知の状態は結果不明に倒す。
_NOT_SENT_STATUSES = ("unavailable", "held", "limited", "rate_limited")


def _normalize_executor_result(raw: Any) -> ExecutorResult:
    """実行器の戻り値を全型で同じ規則に正規化する (P0-04)。

    - 成功は「status が明示的に ok で、answer が文字列」のときだけ。
      空辞書・単独の False/None・数値などは成功にしない (結果不明)。
    - 未送信として代替を許すのは、status が未送信系で、かつ ``sent`` が明示的に
      False のときだけ。ExecutorResult でも辞書でも同じ。
    - 'unknown_result' / 'unknown' は sent / unknown に関係なく結果不明。
    - それ以外 (未知の status・欠落・型違い) はすべて結果不明。
    """
    unknown = ExecutorResult(status="unknown_result",
                             reason_code="unknown_result", sent=True,
                             unknown=True)
    if isinstance(raw, ExecutorResult):
        status, answer, reason = raw.status, raw.answer, raw.reason_code
        sent, flagged_unknown = raw.sent, raw.unknown
        if type(flagged_unknown) is not bool or (
                sent is not None and type(sent) is not bool):
            return unknown
    elif isinstance(raw, dict):
        status = raw.get("status")
        # 回答欠落を空文字列の成功にしない (P0-04)。成功には answer が必要。
        answer = raw.get("answer") if "answer" in raw else None
        reason = raw.get("reason_code", "")
        sent = raw.get("sent")
        unknown_flag = raw.get("unknown", False)
        if type(unknown_flag) is not bool or (
                sent is not None and type(sent) is not bool):
            return unknown  # 不正な型は厳密に拒否 (結果不明)
        flagged_unknown = unknown_flag
    elif isinstance(raw, str):
        if not raw.strip():
            return unknown  # 空文字列の戻り値は成功にしない
        return ExecutorResult(status="ok", answer=raw, sent=True)
    else:
        return unknown
    if not isinstance(status, str) or not status:
        return unknown
    raw_reason = str(reason or "").strip()
    reason = safe_reason_code(reason, "")
    if raw_reason and not reason:
        # 許可リスト外の理由コードを空に落とすと「代替可」の既定理由に化ける。
        # 未登録のまま印を残し、ゲート側で代替せず保留にする (Astra第5回 C-2③)。
        reason = "reason_unregistered"
    if status in _UNKNOWN_STATUSES or flagged_unknown:
        return ExecutorResult(status="unknown_result",
                              reason_code=reason or "unknown_result",
                              sent=True, unknown=True)
    if status in _OK_STATUSES:
        if not isinstance(answer, str) or not answer.strip():
            return unknown
        if sent is False:
            # 回答があるのに「送っていない」は矛盾 (P0-04)。成功へ丸めず結果不明。
            return unknown
        return ExecutorResult(status="ok", answer=answer, reason_code=reason,
                              sent=True)
    if status in _NOT_SENT_STATUSES and sent is False:
        if isinstance(answer, str) and answer.strip():
            # 未送信なのに回答がある矛盾は代替せず結果不明 (P0-04)
            return unknown
        return ExecutorResult(status=status,
                              answer=answer if isinstance(answer, str) else "",
                              reason_code=reason, sent=False)
    return ExecutorResult(status="unknown_result",
                          reason_code=reason or "unknown_result",
                          sent=True, unknown=True)


__all__ = [
    "AdapterEntry", "AdapterRegistry", "DefinitiveUnavailable",
    "ExecutorResult", "LimitedUnavailable", "NotSent", "RUNTIME_STATUSES",
    "REASON_CODES", "RateLimitUnavailable", "RateLimited",
    "UnknownResultError", "ALLOWED_REASON_CODES", "safe_reason_code",
]
