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


@dataclass
class ExecutorResult:
    """実行器の結果。sent/unknown で代替可否を判定できるようにする。"""

    status: str = "ok"          # ok / held / failed / unavailable / unknown_result
    answer: str = ""
    reason_code: str = ""
    sent: bool = False          # 外部へ送信した (かもしれない) か
    unknown: bool = False       # 送信後の結果が不明か

    @property
    def ok(self) -> bool:
        return self.status == "ok" and not self.unknown


class DefinitiveUnavailable(Exception):
    """未送信が確実な利用不能 (上限拒否・未接続など)。代替可。"""

    def __init__(self, reason_code: str = "unavailable", *, sent: bool = False,
                 message: str | None = None):
        self.reason_code = str(reason_code or "unavailable")
        self.sent = bool(sent)
        self.unknown = False
        super().__init__(message or self.reason_code)


class RateLimited(DefinitiveUnavailable):
    """上限到達。処理されなかったと確認できる拒否として代替可。"""

    def __init__(self, reason_code: str = "limited", *, sent: bool = False,
                 until: Any = None, message: str | None = None):
        self.until = until
        super().__init__(reason_code or "limited", sent=sent, message=message)


# 別名 (呼び出し側の好みに合わせる)
RateLimitUnavailable = RateLimited
LimitedUnavailable = RateLimited


class UnknownResultError(Exception):
    """送信後の結果が不明 (タイムアウト等)。代替・再送は禁止。"""

    def __init__(self, reason_code: str = "unknown_result", *, sent: bool = True,
                 message: str | None = None):
        self.reason_code = str(reason_code or "unknown_result")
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
        if entry is not None and entry.status_probe is not None:
            # 状態確認は記録済みの realpath でだけ起動する (PATH は引き直さない)。
            # 同一性照合と auth_check 許可の確認は呼び出し側 (入口) の責務。
            realpath = (discovery_entry or {}).get("realpath")
            if not realpath:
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
            requested = _requested_efforts(profile, candidate_ids)
            if entry.supported_efforts is not None and any(
                    e not in entry.supported_efforts for e in requested):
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

        runtime = {cand_id: status for cand_id in candidate_ids}
        # verify_fn が候補別の状態を返した場合はそれを優先する。
        per_candidate = extra.pop("candidates", None)
        if isinstance(per_candidate, dict):
            for cand_id, cand_status in per_candidate.items():
                runtime[str(cand_id)] = _status_of(cand_status, status)
        result = {
            "connection_id": connection_id, "adapter": adapter_id,
            "status": status, "reason_code": reason_code,
            "verified": status == "ready",
            "candidates": runtime, "runtime": dict(runtime),
            **extra,
        }
        if isinstance(runtime_store, dict):
            runtime_store.update(runtime)
        elif runtime_store is not None and hasattr(runtime_store, "update"):
            runtime_store.update(runtime)
        return result

    # --- 実行 (注入 executor の結果分類のみ) ------------------------------
    def execute(self, adapter_id: str, spec: dict, prompt: str) -> ExecutorResult:
        entry = self.get(adapter_id)
        if entry is None or entry.executor is None:
            return ExecutorResult(status="held", reason_code="executor_missing",
                                  sent=False)
        try:
            raw = entry.executor(spec, prompt)
        except DefinitiveUnavailable as exc:
            return ExecutorResult(status="unavailable", reason_code=exc.reason_code,
                                  sent=exc.sent, unknown=exc.sent)
        except UnknownResultError as exc:
            return ExecutorResult(status="unknown_result",
                                  reason_code=exc.reason_code,
                                  sent=True, unknown=True)
        except Exception:
            return ExecutorResult(status="unknown_result",
                                  reason_code="unknown_result",
                                  sent=True, unknown=True)
        return _normalize_executor_result(raw)


def _status_of(value: Any, default: str = "unverified") -> str:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, dict) and value.get("status"):
        return str(value["status"])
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


def _normalize_executor_result(raw: Any) -> ExecutorResult:
    if isinstance(raw, ExecutorResult):
        return raw
    if isinstance(raw, dict):
        status = str(raw.get("status") or "ok")
        return ExecutorResult(
            status=status, answer=str(raw.get("answer") or ""),
            reason_code=str(raw.get("reason_code") or ""),
            sent=bool(raw.get("sent", status == "ok")),
            unknown=bool(raw.get("unknown", False)))
    if raw is None:
        return ExecutorResult(status="unknown_result",
                              reason_code="unknown_result",
                              sent=True, unknown=True)
    return ExecutorResult(status="ok", answer=str(raw), sent=True)


__all__ = [
    "AdapterEntry", "AdapterRegistry", "DefinitiveUnavailable",
    "ExecutorResult", "LimitedUnavailable", "RUNTIME_STATUSES",
    "REASON_CODES", "RateLimitUnavailable", "RateLimited",
    "UnknownResultError",
]
