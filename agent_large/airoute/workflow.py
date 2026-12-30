"""工程ワークフロー (Chronos Loop モデル選択設計 §4.2・§5・§6-4)。

設計 → 実装 → レビューは3回の独立した工程呼び出し。前工程が
held / failed なら後続を呼ばない。代替 (fallback) の判断はここ1か所に
集約し、送信後の結果が不明な例外は次候補へ流さない。

- 実行器は候補IDごとに注入する: ``executors[candidate_id](spec_dict, prompt) -> str``
- ``runtime`` は候補ID→状態 (str または {"status": ...})。
  ``runtime=None`` は状態情報なし (実行器登録を信頼)、dict を渡した場合は
  ``ready`` でない候補 (未掲載 = unverified 含む) を実行しない。
- ``@muse`` 担当・``on_unavailable="muse"`` 代替はホスト連携を仮定せず
  ``held`` / ``pending_host`` の依頼を返し、``resume_host_result`` で再開する。
  これは「待ち」ではなく、ホスト (Muse) が今その工程を自分でやる合図。
  保留記録は ``pending_store`` に永続化でき (プロンプト本文は保存しない)、
  別プロセスから request_id と回答だけで再開できる。期限は24時間。
- 外部送信は ``send`` 許可 (接続ID集合) がないと実行器を呼ばない。
  代替 (fallback) 経由でも許可のない外部へは送らない。ただし
  ``on_unavailable="muse"`` の工程だけは、課金・送信未許可の
  ``blocked`` からも Muse へ回す (外部送信も課金もしないため)。
  ``unknown_result`` はどこにも回さない。
- 監査 (audit) には本文・回答を入れず、工程・版・希望先・実行先・理由だけ残す。
"""
from __future__ import annotations

import copy
import errno
import fcntl
import hashlib
import math
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .adapters import safe_reason_code
from .consent import ConsentAuthority
from ..safety import exthold
from .execgate import (ExecGate, ExecutionRequest, body_digest,
                       capability_of)

try:  # profile.py (並行実装) の定数・同一判定があれば使う。無ければ設計書の値。
    from .profile import CORE_ROLES as _PROFILE_CORE_ROLES
    from .profile import MUSE_TARGET as _PROFILE_MUSE_TARGET
    from .profile import same_model as _profile_same_model
    from .profile import apply_role_override as _apply_role_override
except Exception:  # pragma: no cover - profile 未配置時
    _PROFILE_CORE_ROLES = None
    _PROFILE_MUSE_TARGET = None
    _profile_same_model = None

    def _apply_role_override(cfg, override):  # pragma: no cover
        out = copy.deepcopy(cfg)
        if isinstance(override, str):
            out["target"] = override
        elif isinstance(override, dict):
            out.update({k: v for k, v in copy.deepcopy(override).items()
                        if k != "enabled"})
        return out

MUSE_TARGET = _PROFILE_MUSE_TARGET if isinstance(_PROFILE_MUSE_TARGET, str) \
    and _PROFILE_MUSE_TARGET else "@muse"
CORE_ROLES = tuple(_PROFILE_CORE_ROLES) if _PROFILE_CORE_ROLES else (
    "design", "implementation", "review")

# 代替してはいけない runtime 状態 (送信済みかもしれない)
_NO_FALLBACK_STATUSES = ("unknown_result", "pending_host")


def stage_input_digest(role: str, prompt: str, diff_id: str = "") -> str:
    """工程入力の同一性ダイジェスト（run_stage と run_pipeline の共通の正本）。

    CL-05: 単工程APIとパイプラインAPIで、空の差分IDの扱いが違うと同じ入力が
    別入力に見え、完了済み工程が再発行されていた。両APIはこの1関数だけを使う。
    差分IDは空でも区切りを含めて計算する（パイプラインが従来から記録している形）。
    """
    return hashlib.sha256(
        f"{role}\n{prompt}\n{diff_id or ''}".encode("utf-8")).hexdigest()


def stage_input_digest_forms(role: str, prompt: str,
                             diff_id: str = "") -> tuple[str, ...]:
    """同じ入力を表す全ての既存形式（先頭が正本）。既存の完了記録との互換用。

    旧単工程API: ``sha256(role\nprompt)``（reviewで差分IDが本文に無ければ
    ``prompt\n[diff_id: X]`` を足した本文）。旧パイプライン: 正本と同じ形。
    本文・役割・差分IDが違えばどの形式にも一致しない（入力変更は別入力のまま）。
    """
    forms = [stage_input_digest(role, prompt, diff_id)]
    plain = hashlib.sha256(f"{role}\n{prompt}".encode("utf-8")).hexdigest()
    forms.append(plain)
    if role == "review" and diff_id and diff_id not in prompt:
        appended = f"{prompt}\n[diff_id: {diff_id}]"
        forms.append(hashlib.sha256(
            f"{role}\n{appended}".encode("utf-8")).hexdigest())
    return tuple(dict.fromkeys(forms))


class StageWorkflow:
    """profile の工程割り当てに従って1工程ずつ実行・保留・再開する。"""

    PENDING_TTL_SECONDS = 24 * 60 * 60

    def __init__(self, profile: dict, *,
                 executors: dict[str, Callable] | None = None,
                 runtime: dict[str, Any] | None = None,
                 host: Any = None,
                 audit: list | None = None,
                 pending_store: Any = None,
                 send_approved=None,
                 identity_check: Callable | None = None,
                 now_fn: Callable | None = None,
                 user_id: str = "", vm_generation: Any = 0,
                 vm_id: str | None = None,
                 journal: Any = None, killswitch: Any = None,
                 generation_check: Callable | None = None,
                 pool: Any = None, cost_pct: float = 0.0,
                 supported_efforts: dict[str, Any] | None = None,
                 strict_order: bool = True, domain: str = "",
                 skill: str = "",
                 require_stop_target: bool | None = None):
        self.profile = profile if isinstance(profile, dict) else {}
        # 依頼IDの束縛 (P0-05): 利用者・VM識別子・VM世代が違う結果は受け取らない。
        self.user_id = str(user_id or "")
        self.vm_generation = vm_generation
        self.pending_store = pending_store
        if vm_id is not None:
            self.vm_id = str(vm_id)
        else:
            vm_id_fn = getattr(pending_store, "vm_id", None)
            self.vm_id = str(vm_id_fn()) if callable(vm_id_fn) else ""
        # 送信前の操作意図の永続化 (P0-04)。None なら再起動をまたぐ保持はない。
        self.journal = journal
        self.killswitch = killswitch
        # 共有利用枠 (接続/契約単位。P0-04)
        self.pool = pool
        try:
            _cost = float(cost_pct or 0.0)
            if isinstance(cost_pct, bool) or not math.isfinite(_cost) \
                    or _cost < 0:
                _cost = math.nan
        except (TypeError, ValueError):
            _cost = math.nan
        self.cost_pct = _cost
        # 接続IDまたはアダプターID -> 対応思考量の集合 (override 再検証用。P0-03)
        self.supported_efforts = (dict(supported_efforts)
                                  if supported_efforts is not None else None)
        # 工程順は既定で強制する (P0-05)。単段の試験・隔離用途だけが
        # strict_order=False を明示できる。
        self.strict_order = bool(strict_order)
        if not self.strict_order and not exthold.test_path_enabled():
            # 工程順の省略は隔離試験専用 (Astra第5回 C-3)。公開入口では不可。
            raise ValueError("strict_order=False は隔離試験専用")
        self.domain = str(domain or "")
        self.skill = str(skill or "")
        # 停止対象 (分野) を解決できない実行を保留する (Astra第5回)
        # 既定は停止装置があるとき有効 (Router と同じ。Astra第6回前監査 P0-4)
        self.require_stop_target = (killswitch is not None
                                    if require_stop_target is None
                                    else bool(require_stop_target))
        # 起動直前に VM世代 (import による入替え) が変わっていないか確認する。
        self.generation_check = generation_check
        self.executors: dict[str, Callable] = dict(executors or {})
        self.runtime = runtime  # None = 状態ゲートなし / dict = ready のみ実行
        self.host = host
        self.audit: list = audit if audit is not None else []
        # send 許可のある接続IDだけの集合、または判定関数。
        # 既定は空 = 外部へ送らない (fail closed)。
        self.send_approved = send_approved
        # 実行ファイル同一性の照合。False なら binary_changed。
        self.identity_check = identity_check
        self._now_fn = now_fn or time.time
        self._mem_pending: dict = {}              # 保存先なし時の保留記録
        self._implementation_actual: dict[str, str] = {}  # job_id -> candidate
        self._implementation_actual_default: str | None = None
        # (job, role, input_digest) -> 記録。stage_id は追跡用で業務キーに含めない
        self._unknown: dict[tuple[str, str, str], dict] = {}
        # 実行中の (job, 工程)。同じ工程の再入・並行実行を拒否する (P1-3)
        self._inflight: set = set()
        self._inflight_lock = threading.Lock()

    def _stop_reason(self) -> str:
        """停止の理由 (空文字なら実行可)。破損・不明も停止として扱う (P0-08)。"""
        if self.killswitch is None:
            return ""
        try:
            ok, reason = self.killswitch.check_automatic(
                self.domain, self.skill,
                require_target=self.require_stop_target)
        except Exception:
            return "stop_state_unreadable"
        return "" if ok else (reason or "stopped")

    # --- profile 読み取り --------------------------------------------------
    @property
    def revision(self) -> Any:
        return self.profile.get("revision", 0)

    def _roles(self) -> dict:
        roles = self.profile.get("roles")
        return roles if isinstance(roles, dict) else {}

    def _candidates(self) -> dict:
        cands = self.profile.get("candidates")
        return cands if isinstance(cands, dict) else {}

    def _connections(self) -> dict:
        conns = self.profile.get("connections")
        return conns if isinstance(conns, dict) else {}

    def _candidate_connection(self, candidate_id: str) -> str:
        if not math.isfinite(self.cost_pct) or self.cost_pct < 0:
            return "blocked", "invalid_cost"
        cand = self._candidates().get(candidate_id)
        if isinstance(cand, dict):
            return str(cand.get("connection") or "")
        return ""

    def _candidate_model(self, candidate_id: str) -> str:
        if not math.isfinite(self.cost_pct) or self.cost_pct < 0:
            return "blocked", "invalid_cost"
        cand = self._candidates().get(candidate_id)
        if isinstance(cand, dict):
            return str(cand.get("model") or "")
        if isinstance(cand, str):
            return cand
        return ""

    def _billing_block(self, candidate_id: str) -> str:
        """課金区分による実行不可理由。空文字なら実行可。

        billing=unknown は実行保留、metered は allow_metered 必須 (設計 §4.1)。
        料金不明では自動代替しないため、呼び出し側は保留として返す。
        """
        conn_id = self._candidate_connection(candidate_id)
        conn = self._connections().get(conn_id)
        if conn is None:
            # 接続を一切定義していない profile (候補だけ) では判定材料が
            # ないので実行器登録に委ねる。
            if not self._connections():
                return ""
            return "unknown_connection" if conn_id else "billing_unknown"
        billing = str(conn.get("billing") or "unknown") if isinstance(conn, dict) \
            else "unknown"
        if billing == "unknown":
            return "billing_unknown"
        if billing == "metered" and not self.profile.get("allow_metered"):
            return "billing_metered_not_allowed"
        return ""

    def _runtime_status(self, candidate_id: str) -> str:
        """確認状態は候補IDだけで参照する (P0-03)。

        接続IDと同名の別候補の確認状態を流用しないため、接続IDへの
        フォールバックは行わない。"""
        if self.runtime is None:
            # 確認状態が与えられないときは ready 扱いにしない (P0-03)。
            return "unverified"
        value = self.runtime.get(candidate_id)
        if isinstance(value, dict):
            return str(value.get("status") or "unverified")
        if isinstance(value, str) and value:
            return value
        return "unverified"

    # --- 同一モデル判定 ----------------------------------------------------
    def _same_model(self, a: str | None, b: str | None):
        """True=同一 / False=別 / None=同一性不明 (profile.same_model 準拠)。"""
        if _profile_same_model is not None:
            try:
                return _profile_same_model(self.profile, a, b)
            except Exception:
                pass
        if not a or not b:
            return None
        if a == b:
            return True
        if MUSE_TARGET in (a, b):
            return False
        cand_a = self._candidates().get(a)
        cand_b = self._candidates().get(b)
        if not isinstance(cand_a, dict) or not isinstance(cand_b, dict):
            return None
        model_a, model_b = self._candidate_model(a), self._candidate_model(b)
        if not model_a or not model_b:
            return None
        if (self._candidate_connection(a) == self._candidate_connection(b)
                and model_a == model_b):
            return True
        names_a = {model_a, a, *(cand_a.get("aliases") or [])}
        names_b = {model_b, b, *(cand_b.get("aliases") or [])}
        if (set(cand_a.get("aliases") or []) & names_b) or \
                (set(cand_b.get("aliases") or []) & names_a):
            return True
        if model_a == model_b:
            return None  # 同名でも接続が違えば同一実体か不明
        return False

    def set_implementation_actual(self, candidate: str, job_id: str | None = None) -> None:
        """実装工程の実際の担当を記録する (独立レビュー判定用)。永続化する。

        保存失敗は握りつぶさない (P0-05: 失敗時に設定上の担当へ戻さない)。"""
        if job_id is not None:
            def save(data):
                data.setdefault("actuals", {})[str(job_id)] = str(candidate)
            self._pending_update(save)
            self._implementation_actual[str(job_id)] = str(candidate)
        else:
            self._implementation_actual_default = str(candidate)

    _ACTUAL_UNREADABLE = "\x00unreadable"

    def _implementation_actual_for(self, job_id: str) -> str | None:
        if str(job_id) in self._implementation_actual:
            return self._implementation_actual[str(job_id)]
        try:
            stored = (self._pending_snapshot().get("actuals") or {}).get(
                str(job_id))
        except Exception:
            # 実担当の記録を読めないとき、設定上の担当へ推定復帰しない (P0-05)。
            return self._ACTUAL_UNREADABLE
        if stored:
            return str(stored)
        if self._implementation_actual_default:
            return self._implementation_actual_default
        cfg = self._roles().get("implementation")
        if isinstance(cfg, dict) and cfg.get("target"):
            return str(cfg["target"])
        return None

    def _distinct_block(self, role: str, target: str, job_id: str) -> str:
        """独立レビュー必須時の保留理由。空文字なら実行可。"""
        if role != "review" or not self.profile.get("require_distinct_reviewer"):
            return ""
        actual = self._implementation_actual_for(job_id)
        if actual == self._ACTUAL_UNREADABLE:
            return "reviewer_identity_unknown"
        if actual is None:
            return ""  # 実績も設定も無ければ同一とは判定しない
        same = self._same_model(target, actual)
        if same is True:
            return "reviewer_not_distinct"
        if same is None:
            # 同一性が分からなければ保留する (設計 §3)。
            return "reviewer_identity_unknown"
        return ""

    # --- 結果・監査 --------------------------------------------------------
    def _result(self, *, status: str, reason_code: str, role: str,
                desired_target: str | None, actual_target: str | None,
                job_id: str, stage_id: str, answer: str | None = None,
                answer_ref: str = "",
                request: dict | None = None, attempts: list | None = None,
                on_unavailable: str = "",
                handoff: dict | None = None) -> dict:
        """工程結果を作る。返却値の契約 (answer / answer_available / answer_ref):

        * ``answer``: この戻り値で本文が取得できるときだけ文字列。取得できない
          (再利用・未完了・保留) ときは空文字ではなく ``None``。
        * ``answer_available``: ``answer`` が取得できるか (``answer is not None``)。
          本文が本当に空文字だった場合 (True + "") と再取得不可 (False + None) を
          区別するための明示フラグ。
        * ``answer_ref``: 非機密な参照ID (完了記録ID ``cmp-<job>-<role>-<連番>``
          など)。本文・本文由来の値 (ハッシュ等) は含めない。完了していない
          結果では空文字。
        """
        result = {
            "status": status, "reason_code": reason_code, "role": role,
            "desired_target": desired_target, "actual_target": actual_target,
            "answer": answer, "answer_available": answer is not None,
            "answer_ref": str(answer_ref or ""),
            "request": request, "revision": self.revision,
            "job_id": job_id, "stage_id": stage_id,
            "attempts": list(attempts or []),
            "on_unavailable": on_unavailable,
        }
        if handoff is not None:
            result["handoff"] = handoff
            result["next_actions"] = [
                "muse_performs_stage_now",
                "resume_with_request_id_and_answer"]
        # 監査には本文・回答を残さない (設計 §6)。
        self.audit.append({
            "role": role, "revision": self.revision,
            "desired_target": desired_target, "desired": desired_target,
            "actual_target": actual_target, "actual": actual_target,
            "reason_code": reason_code, "reason": reason_code,
            "status": status, "job_id": job_id, "stage_id": stage_id,
        })
        return result

    # --- 保留記録の永続化 --------------------------------------------------
    def _pending_update(self, fn):
        """保留記録の読取・判定・更新を1つの排他的な更新として行う (P0-05)。

        ProfileStore ならファイルロックの下で、dict / メモリのみなら
        そのまま。fn(data) は data を直接書き換えて結果を返す。"""
        store = self.pending_store
        if store is None:
            return fn(self._mem_pending)
        if isinstance(store, dict):
            return fn(store)
        update = getattr(store, "update_local_state", None)
        if callable(update):
            return update("pending", fn)
        data = store.load_pending() or {}  # 排他更新のない旧型の保存先
        result = fn(data)
        store.save_pending(data)
        return result

    def _pending_snapshot(self) -> dict:
        store = self.pending_store
        if store is None:
            return self._mem_pending
        if isinstance(store, dict):
            return store
        return store.load_pending() or {}

    def _save_job_override(self, job_id: str, role: str, override: Any) -> None:
        """今回限りの担当変更をジョブ単位で永続化する (P0-05 / 受入12)。"""
        def save(data):
            data.setdefault("job_overrides", {}).setdefault(
                str(job_id), {})[str(role)] = copy.deepcopy(override)
        self._pending_update(save)

    def _load_job_override(self, job_id: str, role: str) -> Any:
        data = self._pending_snapshot()
        return ((data.get("job_overrides") or {}).get(str(job_id)) or {}).get(
            str(role))

    def _start_snapshot(self, job_id: str, role: str) -> dict | None:
        """工程の開始時に確認した親工程の完了IDを固定する (Astra第5回 C-3)。

        完了時はこの値と現在の正本を比較する。読めなければ None (保留)。"""
        try:
            data = self._pending_snapshot()
        except Exception:
            return None
        completed = (data.get("completed_stages") or {}).get(str(job_id)) or {}
        parents = {}
        if role in CORE_ROLES:
            for earlier_role in CORE_ROLES[:CORE_ROLES.index(role)]:
                prev = completed.get(earlier_role)
                parents[earlier_role] = (prev.get("completion_id")
                                         if isinstance(prev, dict) else None)
        # 候補ごとの実体 (モデル・接続) も開始時に固定する。実行中に profile の
        # 候補モデルを書き換えても、実際に送った実体と違う値を完了記録に
        # 残さない (Astra第6回前監査 P1-3)。
        bindings = {}
        try:
            for cid in self._candidates():
                bindings[str(cid)] = (self._candidate_model(cid),
                                      self._candidate_connection(cid))
        except Exception:
            return None
        return {"parents": parents, "revision": self.revision,
                "vm_generation": self.vm_generation, "bindings": bindings}

    @staticmethod
    def _parents_changed(start_parents: dict, job_stages: dict) -> list:
        """開始時の親完了IDと現在の正本が食い違う親工程の一覧。"""
        changed = []
        for earlier_role, started_id in (start_parents or {}).items():
            prev = job_stages.get(earlier_role)
            current_id = prev.get("completion_id") if isinstance(prev, dict) \
                else None
            if started_id != current_id:
                changed.append(earlier_role)
        return changed

    def _record_stage_done(self, job_id: str, role: str, actual: str, *,
                           input_digest: str = "", diff_id: str = "",
                           model: str = "", connection: str = "",
                           start: dict | None = None,
                           out: dict | None = None) -> bool:
        """工程の完了証拠と実担当を同じ排他更新で保存する (P0-05 / C-3)。

        ``out`` が渡されたとき、完了にできた場合だけ ``out["completion_id"]``
        (非機密な完了記録ID) を入れる。

        ``start`` (開始時に固定した親完了ID・設定版・VM世代) が現在の正本と
        食い違う場合 (開始後に上流が再発行された遅延結果) は、完了にも実担当にも
        しない。遅延結果の記録 (late_results) だけを残して False を返す。"""
        def save(data):
            job_stages = data.setdefault("completed_stages", {}).setdefault(
                str(job_id), {})
            if start is not None:
                changed = self._parents_changed(start.get("parents") or {},
                                                job_stages)
                if start.get("revision") != self.revision:
                    changed.append("revision")
                if start.get("vm_generation") != self.vm_generation:
                    changed.append("vm_generation")
                sb = (start.get("bindings") or {}).get(str(actual))
                if str(actual) != MUSE_TARGET and sb is not None \
                        and (self._candidate_model(actual),
                             self._candidate_connection(actual)) != tuple(sb):
                    changed.append("candidate_binding")
                if changed:
                    data.setdefault("late_results", []).append({
                        "job_id": str(job_id), "role": str(role),
                        "actual_target": str(actual),
                        "reason": "stale_parent", "changed": sorted(changed),
                        "at": float(self._now_fn())})
                    return False
            start_binding = None
            if start is not None and str(actual) != MUSE_TARGET:
                sb0 = (start.get("bindings") or {}).get(str(actual))
                start_binding = tuple(sb0) if sb0 is not None else None
            parent_ids = {}
            if role in CORE_ROLES:
                idx = CORE_ROLES.index(role)
                for earlier_role in CORE_ROLES[:idx]:
                    prev = job_stages.get(earlier_role)
                    if isinstance(prev, dict):
                        parent_ids[earlier_role] = prev.get("completion_id")
                # 前工程の完了を記録し直したら下流の完了・保留依頼・実担当を失効させる
                for later in CORE_ROLES[idx + 1:]:
                    job_stages.pop(later, None)
                if role == "design":
                    actuals = data.get("actuals")
                    if isinstance(actuals, dict):
                        actuals.pop(str(job_id), None)
                for rec in (data.get("requests") or {}).values():
                    if isinstance(rec, dict) and rec.get("job_id") == str(job_id) \
                            and rec.get("role") in CORE_ROLES[idx + 1:] \
                            and rec.get("state") == "pending":
                        rec["state"] = "superseded"
            data["seq"] = int(data.get("seq") or 0) + 1
            completion_id = f"cmp-{job_id}-{role}-{data['seq']}"
            if out is not None:
                out["completion_id"] = completion_id
            job_stages[str(role)] = {
                "completion_id": completion_id,
                "actual_target": str(actual),
                "model": model or (start_binding[0] if start_binding
                                   else self._candidate_model(actual)),
                "connection": connection or (start_binding[1] if start_binding
                                             else self._candidate_connection(actual)),
                "input_digest": str(input_digest or ""),
                "diff_id": str(diff_id or ""),
                "parent_completed_ids": parent_ids,
                "seq": data["seq"],
                "revision": self.revision,
                "completed_at": float(self._now_fn()),
                "user_id": self.user_id,
                "vm_id": self.vm_id,
                "vm_generation": self.vm_generation,
            }
            if role == "implementation":
                # 実担当は完了記録と同じ排他更新で保存する (別々に保存しない)
                data.setdefault("actuals", {})[str(job_id)] = str(actual)
            return True
        return bool(self._pending_update(save))

    def _completion_valid(self, rec, role: str, completed_map: dict) -> bool:
        """完了記録が現在の利用者・VM・世代・設定版・担当実体と一致するか。

        PRE-C04: 別 user/VM/世代/revision の完了記録、入力ダイジェストや
        親完了ID・モデル・接続が欠落/不一致の記録は完了として扱わない。"""
        if not isinstance(rec, dict):
            return False
        if not str(rec.get("completion_id") or ""):
            return False
        if str(rec.get("user_id", "")) != self.user_id:
            return False
        if str(rec.get("vm_id", "")) != self.vm_id:
            return False
        if rec.get("vm_generation") != self.vm_generation:
            return False
        if rec.get("revision") != self.revision:
            return False
        if not str(rec.get("input_digest") or ""):
            return False
        actual = str(rec.get("actual_target") or "")
        if not actual:
            return False
        if actual == MUSE_TARGET:
            if str(rec.get("model") or "") or str(rec.get("connection") or ""):
                return False
        else:
            if actual not in self._candidates():
                return False
            model = self._candidate_model(actual)
            connection = self._candidate_connection(actual)
            if not model or not connection:
                return False
            if str(rec.get("model") or "") != model \
                    or str(rec.get("connection") or "") != connection:
                return False
        parents = rec.get("parent_completed_ids")
        if not isinstance(parents, dict):
            return False
        if role in CORE_ROLES:
            for earlier_role in CORE_ROLES[:CORE_ROLES.index(role)]:
                prev = completed_map.get(earlier_role)
                if not isinstance(prev, dict) \
                        or parents.get(earlier_role) != prev.get("completion_id") \
                        or not prev.get("completion_id"):
                    return False
        return True

    def _earlier_stage_blocker(self, job_id: str, role: str,
                               data: dict | None = None, *,
                               require_completed: bool = False) -> str | None:
        """同じジョブで、前の工程が未完了なら理由コードを返す (再起動をまたいで有効)。

        過去の completed 依頼を無条件に完了集合へ復活させない (P0-05)。
        完了として扱うのは現在有効な ``completed_stages`` (上流再発行で
        下流ごと失効する) に存在する工程だけ。"""
        if role not in CORE_ROLES:
            return None
        earlier = CORE_ROLES[:CORE_ROLES.index(role)]
        if not earlier:
            return None
        if data is None:
            data = self._pending_snapshot()
        completed_map = (data.get("completed_stages") or {}).get(str(job_id)) or {}
        completed_roles = {
            r for r in earlier
            if self._completion_valid(completed_map.get(r), r, completed_map)}
        now = float(self._now_fn())
        for rec in (data.get("requests") or {}).values():
            if not isinstance(rec, dict) or rec.get("job_id") != job_id \
                    or rec.get("role") not in earlier \
                    or str(rec.get("user_id", "")) != self.user_id \
                    or rec.get("vm_generation") != self.vm_generation \
                    or (rec.get("vm_id") and self.vm_id
                        and rec.get("vm_id") != self.vm_id):
                continue
            prev_role = rec.get("role")
            if rec.get("state") == "completed":
                # P0-05: 過去の completed 依頼は無条件に完了集合へ再登録しない。
                continue
            # 過去の完了実績があっても、それより新しく発行された未完了依頼
            # (入力が更新された v2 など) があれば、古い完了で後続を解放しない
            # (P0-05)。完了より前の依頼 (完了で消費済み) だけを読み飛ばす。
            done_seq = ((completed_map.get(prev_role) or {}).get("seq")
                        if prev_role in completed_roles else None)
            newer = done_seq is None or int(rec.get("seq") or 0) > int(done_seq)
            if prev_role in completed_roles and not newer:
                continue
            if rec.get("state") == "pending":
                if float(rec.get("expires_at") or 0) >= now:
                    return "earlier_stage_pending"
                return "earlier_stage_incomplete"
            if rec.get("state") in ("expired", "superseded"):
                return "earlier_stage_incomplete"
        if self.journal is not None:
            for prev in earlier:
                try:
                    unresolved = self.journal.unresolved()
                except Exception:
                    return "earlier_stage_unresolved"
                prefix = self._journal_prefix(job_id, prev)

                def _is_prev_unresolved(k):
                    if k.startswith(prefix):
                        return True
                    parts = k.split(":")
                    # 旧形式 wf:user:job:stage:candidate (stage=role の場合)
                    return len(parts) >= 5 and parts[0] == "wf" \
                        and parts[2] == job_id and parts[3] == prev
                if any(_is_prev_unresolved(k) for k in unresolved):
                    return "earlier_stage_unresolved"
        if require_completed or self.strict_order:
            for prev in earlier:
                if prev not in completed_roles:
                    return "earlier_stage_incomplete"
        return None

    def _pending_host(self, *, role: str, prompt: str, job_id: str,
                      stage_id: str, input_digest: str, diff_id: str,
                      desired_target: str | None, attempts: list,
                      on_unavailable: str, effort: Any = None) -> dict:
        """Muse (ホスト) への引渡し依頼を発行する。

        依頼IDは利用者・VM識別子・VM世代・ジョブ・工程・設定版・本文・
        差分ID・新規発行番号に束縛する。入力が変わって新しい依頼を発行
        すると、同じ (ジョブ, 工程) の古い未完了依頼は superseded に失効する。
        完了済み・期限切れの依頼IDは再利用しない。"""
        prompt_digest = body_digest(prompt)
        input_key = hashlib.sha256(json.dumps(
            [self.user_id, self.vm_id, self.vm_generation, job_id,
             self.revision, input_digest, prompt_digest, diff_id,
             role, desired_target, MUSE_TARGET],
            ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        now = float(self._now_fn())

        def issue(data):
            stop_now = self._stop_reason()
            if stop_now:
                return {"_stopped": stop_now}
            requests = data.setdefault("requests", {})
            issued = 0
            reusable = None
            for rid, rec in requests.items():
                if not isinstance(rec, dict):
                    continue
                same_slot = (
                    rec.get("user_id", "") == self.user_id
                    and rec.get("vm_generation") == self.vm_generation
                    and rec.get("vm_id", "") == self.vm_id
                    and rec.get("job_id") == job_id
                    and rec.get("role") == role
                )
                if rec.get("input_key") == input_key:
                    issued = max(issued, int(rec.get("issue_no") or 0))
                    if rec.get("state") == "pending":
                        if float(rec.get("expires_at") or 0) >= now:
                            reusable = dict(rec)  # 同じ入力の未完了依頼を再利用
                        else:
                            rec["state"] = "expired"
                elif same_slot and rec.get("state") == "pending":
                    # 入力・差分・設定が変わったので旧依頼を失効させる (P0-05)
                    rec["state"] = "superseded"
            if reusable is not None:
                return reusable
            issue_no = issued + 1
            data["seq"] = int(data.get("seq") or 0) + 1
            if role in CORE_ROLES:
                idx = CORE_ROLES.index(role)
                later_roles = set(CORE_ROLES[idx + 1:])
                # 前工程を新しい入力で再発行したら、旧完了と下流の完了・
                # 保留依頼・実担当・レビュー実績をまとめて失効させる (P0-05)。
                done = (data.get("completed_stages") or {}).get(job_id)
                if isinstance(done, dict):
                    done.pop(role, None)
                    for later in later_roles:
                        done.pop(later, None)
                if role in ("design", "implementation"):
                    actuals = data.get("actuals")
                    if isinstance(actuals, dict):
                        actuals.pop(job_id, None)
                    self._implementation_actual.pop(str(job_id), None)
                for rec in requests.values():
                    if isinstance(rec, dict) and rec.get("job_id") == job_id \
                            and rec.get("user_id", "") == self.user_id \
                            and rec.get("vm_generation") == self.vm_generation \
                            and rec.get("role") in later_roles \
                            and rec.get("state") == "pending":
                        rec["state"] = "superseded"
            request_id = "req-" + hashlib.sha256(
                f"{input_key}:{issue_no}".encode("utf-8")).hexdigest()[:32]
            if request_id in requests:  # 完了済みIDを再利用しない
                raise RuntimeError("request_id collision")
            rec = {
                "request_id": request_id, "input_key": input_key,
                "issue_no": issue_no, "user_id": self.user_id,
                "vm_id": self.vm_id,
                "vm_generation": self.vm_generation, "job_id": job_id,
                "stage_id": stage_id, "role": role, "revision": self.revision,
                "input_digest": input_digest, "seq": data["seq"],
                # 発行時に確認した親工程の完了ID (遅延結果の検出用。C-3)
                "start_parents": {
                    er: ((((data.get("completed_stages") or {}).get(job_id)
                           or {}).get(er) or {}).get("completion_id"))
                    for er in (CORE_ROLES[:CORE_ROLES.index(role)]
                               if role in CORE_ROLES else ())},
                # プロンプト本文は保存しない (ダイジェストだけ)。
                "prompt_digest": prompt_digest,
                "diff_id": diff_id, "desired_target": desired_target,
                "target": MUSE_TARGET, "effort": effort, "state": "pending",
                "created_at": now, "expires_at": now + self.PENDING_TTL_SECONDS,
            }
            requests[request_id] = rec
            return dict(rec)

        record = self._pending_update(issue)
        if "_stopped" in record:
            return self._result(
                status="held", reason_code=f"stopped:{record['_stopped']}"[:120],
                role=role, desired_target=desired_target, actual_target=None,
                job_id=job_id, stage_id=stage_id, attempts=attempts,
                on_unavailable=on_unavailable)
        request_id = record["request_id"]
        request = {k: record.get(k) for k in
                   ("request_id", "job_id", "stage_id", "role", "revision",
                    "input_digest", "diff_id", "desired_target", "target")}
        request["prompt"] = prompt
        handoff = {
            "kind": "host", "request_id": request_id, "role": role,
            "effort": record.get("effort"), "effort_is_advisory": True,
            "prompt_digest": record.get("prompt_digest"),
            "expires_at": record.get("expires_at"),
            "complete_with": "resume",
        }
        return self._result(
            status="held", reason_code="pending_host", role=role,
            desired_target=desired_target, actual_target=None,
            job_id=job_id, stage_id=stage_id, request=request,
            attempts=attempts, on_unavailable=on_unavailable,
            handoff=handoff)

    def _send_approved(self, candidate_id: str, request=None) -> bool:
        """send 許可は接続IDだけで照合する (P0-03)。

        候補IDと接続IDは別の名前空間なので、候補IDが許可集合に含まれていても
        許可とみなさない (名称の重なりで別接続の許可を誤用しない)。
        接続を持たない候補は許可できない。

        ``send_approved`` が ``ConsentAuthority`` なら、信頼済みの許可保存先を
        読んで検証する (外部実行はこれだけが承認の代わりになる。P0-02)。
        集合・関数は呼出側の自己申告なので、拒否の追加条件としてだけ使い、
        外部実行の承認の代わりにはしない。"""
        approved = self.send_approved
        if approved is None:
            return False
        conn_id = self._candidate_connection(candidate_id)
        if not conn_id:
            return False
        if type(approved) is ConsentAuthority:
            return request is not None and approved.verify(
                request, adapter_id=self._candidate_adapter(candidate_id))
        if callable(approved):
            try:
                return bool(approved(conn_id))
            except Exception:
                return False
        approved_set = {str(a) for a in approved}
        return conn_id in approved_set

    def _candidate_adapter(self, candidate_id: str) -> str:
        conn_id = self._candidate_connection(candidate_id)
        conn = self._connections().get(conn_id)
        if isinstance(conn, dict):
            return str(conn.get("adapter") or "")
        return str(conn or "")

    # --- 1候補の実行 -------------------------------------------------------
    def _spec_dict(self, *, role: str, candidate_id: str, effort: Any,
                   job_id: str, stage_id: str, diff_id: str) -> dict:
        conn_id = self._candidate_connection(candidate_id)
        conn = self._connections().get(conn_id)
        adapter = ""
        if isinstance(conn, dict):
            adapter = str(conn.get("adapter") or "")
        elif isinstance(conn, str):
            adapter = conn
        spec = {
            "candidate_id": candidate_id, "target": candidate_id,
            "connection": conn_id, "adapter": adapter,
            "model": self._candidate_model(candidate_id),
            "role": role, "job_id": job_id, "stage_id": stage_id,
            "diff_id": diff_id, "revision": self.revision,
        }
        # 思考量「指定なし」(null) は引数自体を省略する (設計 §4.1)。
        if effort is not None:
            spec["effort"] = effort
        return spec

    # 自動代替してはいけない確認状態 (別の提供元へ黙って切り替えない)
    _AUTH_BLOCK_STATUSES = ("needs_auth", "auth_expired")

    @staticmethod
    def _business_digest(job_id: str, role: str, input_digest: str,
                         prompt_digest: str = "") -> str:
        """業務キー (PRE-C03 / Astra第5回 C-2①)。

        呼出側が渡す input_digest は自己申告で、同じ本文のまま付け替えるだけで
        別業務にできてしまう。業務キーは実際に送る本文のダイジェスト (正規化済みの
        実入力) から導出し、input_digest は含めない。本文が同じなら input_digest が
        違っても同一の業務操作として扱い、未解決記録を迂回できない。"""
        return hashlib.sha256(json.dumps(
            [str(job_id), str(role), str(prompt_digest or "")],
            ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:32]

    def _journal_key(self, job_id: str, role: str, input_digest: str,
                     candidate_id: str, prompt_digest: str = "") -> str:
        # VM世代は含めない: import で入れ替わっても、結果不明の操作は残す。
        digest = self._business_digest(job_id, role, input_digest,
                                       prompt_digest)
        return f"wf:{self.user_id}:{job_id}:{role}:{digest}:{candidate_id}"

    def _journal_prefix(self, job_id: str, role: str,
                        input_digest: str | None = None,
                        prompt_digest: str = "") -> str:
        if input_digest is None:
            return f"wf:{self.user_id}:{job_id}:{role}:"
        digest = self._business_digest(job_id, role, input_digest,
                                       prompt_digest)
        return f"wf:{self.user_id}:{job_id}:{role}:{digest}:"

    def _effort_supported(self, candidate_id: str, effort: Any) -> bool:
        """override 等で指定された思考量が接続の対応範囲内か (P0-03)。

        PRE-C11: 対応表を使う経路では、対応思考量が不明な adapter は
        effort=None (指定なし) でも許可しない。対応表自体を使わない
        隔離用の呼出 (supported_efforts=None) だけ従来どおり。"""
        if self.supported_efforts is None:
            return True
        conn_id = self._candidate_connection(candidate_id)
        conn = self._connections().get(conn_id)
        adapter = conn.get("adapter") if isinstance(conn, dict) else conn
        allowed = self.supported_efforts.get(conn_id)
        if allowed is None and adapter:
            allowed = self.supported_efforts.get(str(adapter))
        if allowed is None:
            return False
        if effort is None:
            return True  # 対応範囲が判明している adapter の既定思考量
        return str(effort) in {str(e) for e in allowed}

    def _try_candidate(self, *, role: str, candidate_id: str, effort: Any,
                       prompt: str, job_id: str, stage_id: str,
                       diff_id: str, data_tags=None,
                       input_digest: str = "") -> tuple[str, Any]:
        """候補を1回だけ試す。実行器の呼出は共通ゲート (ExecGate) を通す。

        戻り値 (kind, payload):
          ("ok", answer) / ("unavailable", reason_code) 未送信で代替可 /
          ("unknown", reason_code) 送信後不明で代替不可 /
          ("blocked", reason_code) 課金・許可・認証・停止等で代替不可の保留
        """
        if not math.isfinite(self.cost_pct) or self.cost_pct < 0:
            return "blocked", "invalid_cost"
        cand = self._candidates().get(candidate_id)
        conn_id = self._candidate_connection(candidate_id)
        conn = self._connections().get(conn_id)
        if (isinstance(cand, dict) and cand.get("enabled") is False) or \
                (isinstance(conn, dict) and conn.get("enabled") is False):
            # 利用停止は即時反映。未送信の利用不能として代替分岐に乗せる。
            return "unavailable", "disabled"
        if self.profile.get("muse_only"):
            # muse_only のときは外部経路を閉じる (候補・手動変更を含む)。
            return "blocked", "muse_only"
        billing_block = self._billing_block(candidate_id)
        if billing_block:
            return "blocked", billing_block
        status = self._runtime_status(candidate_id)
        if status != "ready":
            if status in _NO_FALLBACK_STATUSES:
                return "unknown", status
            if status in self._AUTH_BLOCK_STATUSES:
                return "blocked", status
            return "unavailable", status
        executor = self.executors.get(candidate_id)
        if executor is None:
            return "unavailable", "executor_missing"
        # 公開版は外部実行をコード上で保留する (Astra第5回 C-1)。利用枠の予約・
        # ジャーナル・承認の消費・実行器の呼出のどれにも進まない。
        if exthold.external_held() and capability_of(executor) is not False:
            return "blocked", exthold.HOLD_REASON
        # 共有契約枠 (接続単位。P0-04)
        if self.pool is not None and conn_id:
            decision = self.pool.can_use(conn_id, cost_pct=self.cost_pct,
                                         now=self._now_fn())
            if not decision.allowed:
                return "unavailable", "limited"
        spec = self._spec_dict(role=role, candidate_id=candidate_id,
                               effort=effort, job_id=job_id,
                               stage_id=stage_id, diff_id=diff_id)
        billing = str(conn.get("billing") or "unknown") \
            if isinstance(conn, dict) else "unknown"
        data_class = ",".join(sorted(str(t) for t in data_tags)) \
            if data_tags else "general"
        request = ExecutionRequest(
            user_id=self.user_id, stage=role,
            operation_id=self._journal_key(
                job_id, role, input_digest, candidate_id,
                prompt_digest=body_digest(prompt)),
            connection=conn_id, model=self._candidate_model(candidate_id),
            effort=None if effort is None else str(effort),
            body_sha256=body_digest(prompt), data_class=data_class,
            cost_condition=billing)

        # 契約単位の利用枠は送信前に引き当てる。未確定 (結果不明) でも維持し、
        # 確実に未送信と分かった場合だけ戻す (P0-04)。
        reservation = None
        if self.pool is not None and conn_id and self.cost_pct \
                and hasattr(self.pool, "reserve"):
            reservation = self.pool.reserve(conn_id, cost_pct=self.cost_pct)
            if reservation is None:
                return "unavailable", "limited"

        def preflight():
            """呼出の直前に、許可・同一性・VM世代・利用枠を最新の状態で確認し直す。

            既に予約を取った場合は費用を二重計上しない (cost_pct=0 で
            ロック・上限だけ確認する。P0-04)。"""
            if not self._send_approved(candidate_id, request):
                # send 許可なし。代替経由でもほかの外部AIへは送らない。
                return "blocked", "send_not_approved"
            if not self._effort_supported(candidate_id, effort):
                return "blocked", "unsupported_effort"
            if self.pool is not None and conn_id:
                check_cost = 0.0 if reservation is not None else self.cost_pct
                decision = self.pool.can_use(conn_id, cost_pct=check_cost,
                                             now=self._now_fn())
                if not decision.allowed:
                    return "not_sent", "limited"
            if self.generation_check is not None:
                try:
                    same_generation = self.generation_check()
                except Exception:
                    same_generation = False
                if same_generation is not True:
                    return "blocked", "vm_generation_changed"
            if self.identity_check is not None:
                try:
                    identical = self.identity_check(candidate_id)
                except Exception:
                    identical = None
                if identical is False:
                    # まだ送っていないので代替してよい
                    return "not_sent", "binary_changed"
                if identical is not True:
                    # 確認情報の欠落・不明は保留 (None を許可扱いにしない)
                    return "blocked", "identity_unknown"
            return None

        gate = ExecGate(killswitch=self.killswitch, journal=self.journal,
                        clock=self._now_fn, domain=self.domain,
                        skill=self.skill,
                        require_stop_target=self.require_stop_target)
        res = gate.run(request, executor, spec, prompt, preflight=preflight,
                       consent_verifier=(
                           self.send_approved
                           if type(self.send_approved) is ConsentAuthority
                           else None),
                       adapter_id=self._candidate_adapter(candidate_id),
                       data_tags=data_tags,
                       exclusive_prefix=self._journal_prefix(
                           job_id, role, input_digest,
                           prompt_digest=body_digest(prompt)),
                       inflight_prefix=self._journal_prefix(job_id, role))
        if res.kind in ("not_sent", "blocked") and reservation is not None:
            self.pool.release(reservation)  # 未送信が確実なので戻す
        if res.kind == "ok":
            if reservation is not None and hasattr(self.pool, "settle"):
                self.pool.settle(reservation)
            elif self.pool is not None and conn_id and self.cost_pct \
                    and reservation is None:
                self.pool.consume(conn_id, cost_pct=self.cost_pct)
            return "ok", res.answer
        if res.kind == "not_sent":
            if res.reason == "limited" and self.pool is not None and conn_id:
                if self.pool.get(conn_id) is None:
                    self.pool.upsert({"name": conn_id})
                self.pool.mark_limited(conn_id, res.until)
            return "unavailable", safe_reason_code(res.reason, "unavailable")
        if res.kind == "unknown":
            return "unknown", "unknown_result"
        if res.reason in ("consent_not_verified", "consent_unverifiable",
                          "gate_required"):
            return "blocked", "send_not_approved"  # 送信許可の未取得 (T13)
        return "blocked", res.reason

    # --- 工程実行 ----------------------------------------------------------
    def run_stage(self, role: str, prompt: str, *, job_id: str,
                  stage_id: str | None = None, input_digest: str = "",
                  override: Any = None, diff_id: str = "",
                  data_tags=None, require_prior_completed: bool = False) -> dict:
        stage_id = str(stage_id) if stage_id is not None else str(role)
        job_id = str(job_id)
        # 同じ (job, 工程) の実行中は、本文が違っても再入・並行実行しない。
        # 外部実行が2回走り、完了記録が後勝ちで上書きされるのを防ぐ
        # (Astra第6回前監査 P1-3)。プロセスをまたぐ排他はジャーナル側 (inflight)。
        key = (job_id, str(role))
        with self._inflight_lock:
            busy = key in self._inflight
            if not busy:
                self._inflight.add(key)
        if busy:
            return self._result(
                status="held", reason_code="stage_in_progress", role=role,
                desired_target=None, actual_target=None,
                job_id=job_id, stage_id=stage_id)
        lock_fd = None
        try:
            # インスタンスをまたぐ排他 (OPUS6-C10): model_setup のように呼出しの
            # たびに新しいワークフローを作る経路や、別プロセスの同じ工程も止める。
            lock_state, lock_fd = self._acquire_stage_lock(job_id, role)
            if lock_state != "ok" and lock_state != "none":
                return self._result(
                    status="held",
                    reason_code=("stage_in_progress" if lock_state == "busy"
                                 else "stage_lock_unavailable"),
                    role=role, desired_target=None, actual_target=None,
                    job_id=job_id, stage_id=stage_id)
            return self._run_stage_locked(
                role, prompt, job_id=job_id, stage_id=stage_id,
                input_digest=input_digest, override=override,
                diff_id=diff_id, data_tags=data_tags,
                require_prior_completed=require_prior_completed)
        finally:
            self._release_stage_lock(lock_fd)
            with self._inflight_lock:
                self._inflight.discard(key)

    def _stage_lock_dir(self):
        """工程の排他錠を置く場所。ジャーナルと同じ置き場、無ければ保存先の置き場。
        どちらも無い (メモリだけの) 構成は、共有する相手がいないので錠なし。"""
        path = getattr(self.journal, "path", None)
        if path is not None:
            return Path(path).parent
        directory = getattr(self.pending_store, "dir", None)
        return Path(directory) if directory is not None else None

    def _acquire_stage_lock(self, job_id: str, role: str):
        """(job, 工程) のファイル錠を非ブロッキングで取る。

        戻り値 (状態, fd): ``ok`` 取得 / ``none`` 錠なしの構成 / ``busy`` 他の実行中 /
        ``error`` 錠を作れない (保留に倒す)。flock は開いたファイル記述ごとの錠で、
        同じプロセス内の別インスタンスも別プロセスも止める。保持者が強制終了
        すれば OS が解放するため、古い錠は残らない。"""
        directory = self._stage_lock_dir()
        if directory is None:
            return "none", None
        digest = hashlib.sha256(json.dumps(
            [self.user_id, str(job_id), str(role)],
            ensure_ascii=False).encode("utf-8")).hexdigest()[:32]
        fd = None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(directory / f".stage-{digest}.lock",
                         os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "ok", fd
        except OSError as exc:
            if fd is not None:
                os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return "busy", None
            return "error", None

    @staticmethod
    def _release_stage_lock(fd) -> None:
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _run_stage_locked(self, role: str, prompt: str, *, job_id: str,
                          stage_id: str, input_digest: str = "",
                          override: Any = None, diff_id: str = "",
                          data_tags=None,
                          require_prior_completed: bool = False) -> dict:
        roles = self._roles()
        if role not in roles:
            # 未知工程は judge_chain 等へ流さず実行0回で保留 (設計 §4.2-4)。
            return self._result(
                status="held", reason_code="unknown_role", role=role,
                desired_target=None, actual_target=None,
                job_id=job_id, stage_id=stage_id)
        stop = self._stop_reason()
        if stop:
            # 工程開始・Muse引渡し・後続解放の前に共通の停止判定を通す (P0-08)。
            # 停止中の結果受領 (resume_host_result) と復旧照合は別経路で許可する。
            return self._result(
                status="held", reason_code=f"stopped:{stop}"[:120], role=role,
                desired_target=None, actual_target=None,
                job_id=job_id, stage_id=stage_id)
        # PRE-C03: 業務キーは job_id + role + 入力ダイジェストから導出する。
        # stage_id は追跡用で、変えても unknown / 完了 / 排他を回避できない。
        # CL-05: 入力同一性は run_pipeline と同じ関数で、差分ID付与前の本文から作る。
        digest_forms = stage_input_digest_forms(role, prompt, diff_id)
        if role == "review" and diff_id and diff_id not in prompt:
            prompt = f"{prompt}\n[diff_id: {diff_id}]"
        if not input_digest:
            input_digest = digest_forms[0]
        accepted_digests = (set(digest_forms) if input_digest in digest_forms
                            else {input_digest})
        blocker = self._earlier_stage_blocker(
            job_id, role, require_completed=require_prior_completed)
        if blocker:
            # 3工程は順番に完了させる: 前の工程が未完了の間は次を始めない
            return self._result(
                status="held", reason_code=blocker, role=role,
                desired_target=None, actual_target=None,
                job_id=job_id, stage_id=stage_id)
        # 開始時に確認した親工程の完了IDを固定する (C-3)。完了時の照合に使う。
        start = self._start_snapshot(job_id, role)
        if start is None:
            return self._result(
                status="held", reason_code="stage_state_unreadable", role=role,
                desired_target=None, actual_target=None,
                job_id=job_id, stage_id=stage_id)
        prior_unknown = self._unknown.get(
            (job_id, role, body_digest(prompt)))
        if prior_unknown is None:
            # 同じ (job, 工程) で結果不明が残っている間は、本文が少し違っても
            # (空白だけの変更など) 別業務として再送しない (Astra第6回前監査 P1-4)。
            for (u_job, u_role, _u_digest), rec in self._unknown.items():
                if u_job == job_id and u_role == role:
                    prior_unknown = rec
                    break
        if prior_unknown is None and self.journal is not None:
            # 再起動後も、送信後に結果不明の同一工程は再送しない (PRE-C03)。
            try:
                pending_ops = self.journal.unresolved_prefix(
                    self._journal_prefix(job_id, role))
            except Exception:
                pending_ops = [self._journal_prefix(job_id, role) + "?"]
            if pending_ops:
                actual = pending_ops[0].rsplit(":", 1)[-1] or None
                prior_unknown = {"desired_target": actual,
                                 "actual_target": actual, "attempts": []}
        if prior_unknown is not None:
            # 送信後結果不明の同一ジョブ・工程は照合まで再送・代替しない。
            return self._result(
                status="held", reason_code="unknown_result", role=role,
                desired_target=prior_unknown["desired_target"],
                actual_target=prior_unknown["actual_target"],
                job_id=job_id, stage_id=stage_id,
                attempts=list(prior_unknown["attempts"]))
        cfg = copy.deepcopy(roles[role]) if isinstance(roles[role], dict) else {}
        if cfg.get("enabled") is False:
            # 追加工程は明示的に有効化したときだけ呼ぶ (設計 §3)。
            # override では復活させない (今回限りの変更は担当の差し替えだけ)。
            return self._result(
                status="held", reason_code="role_disabled", role=role,
                desired_target=str(cfg["target"]) if cfg.get("target") else None,
                actual_target=None, job_id=job_id, stage_id=stage_id)
        # 今回限りの担当変更は、まずローカルに適用し検証が通った後で永続化する
        # (不正な override を保存しない。P0-05 / 受入12)。
        effective_override = override
        if effective_override is None:
            effective_override = self._load_job_override(job_id, role)
        if effective_override is not None:
            # profile 本体は書き換えない。計画 (model_setup plan) と同じ関数。
            cfg = _apply_role_override(cfg, effective_override)
        desired = cfg.get("target")
        desired = str(desired) if desired else None
        on_unavailable = str(cfg.get("on_unavailable") or "ask")
        if on_unavailable not in ("ask", "wait", "fallback", "muse"):
            on_unavailable = "ask"
        attempts: list[str] = []

        if desired is None:
            return self._result(
                status="held", reason_code="unassigned", role=role,
                desired_target=None, actual_target=None, job_id=job_id,
                stage_id=stage_id, on_unavailable=on_unavailable)

        # 同じ入力で完了済みの工程は、Muse直接指定を含めて再発行しない (P0-05)。
        # 新しい入力の明示的な再発行 (input_digest が異なる) は区別する。
        try:
            completed_map = ((self._pending_snapshot()
                              .get("completed_stages") or {})
                             .get(job_id) or {})
            done_rec = completed_map.get(role)
        except Exception:
            completed_map = {}
            done_rec = {}  # 読めないときは保留
        if done_rec is not None and role in CORE_ROLES and (
                done_rec == {}
                or self._completion_valid(done_rec, role, completed_map)):
            same_input = bool(
                not done_rec.get("input_digest")
                or done_rec.get("input_digest") in accepted_digests)
            if desired != MUSE_TARGET or same_input:
                return self._result(
                    status="held", reason_code="stage_already_completed",
                    role=role, desired_target=desired, actual_target=None,
                    job_id=job_id, stage_id=stage_id,
                    on_unavailable=on_unavailable)

        if desired == MUSE_TARGET:
            block = self._distinct_block(role, desired, job_id)
            if block:
                return self._result(
                    status="held", reason_code=block,
                    role=role, desired_target=desired, actual_target=None,
                    job_id=job_id, stage_id=stage_id,
                    on_unavailable=on_unavailable)
            if override is not None:
                self._save_job_override(job_id, role, override)
            return self._pending_host(
                role=role, prompt=prompt, job_id=job_id, stage_id=stage_id,
                input_digest=input_digest, diff_id=diff_id,
                desired_target=desired, attempts=attempts,
                on_unavailable=on_unavailable, effort=cfg.get("effort"))

        if self.profile.get("muse_only"):
            # muse_only: 外部候補・手動変更を含めて外部経路を閉じる。
            return self._result(
                status="held", reason_code="muse_only", role=role,
                desired_target=desired, actual_target=None, job_id=job_id,
                stage_id=stage_id, on_unavailable=on_unavailable)

        if desired not in self._candidates():
            return self._result(
                status="held", reason_code="unknown_candidate", role=role,
                desired_target=desired, actual_target=None, job_id=job_id,
                stage_id=stage_id, on_unavailable=on_unavailable)

        block = self._distinct_block(role, desired, job_id)
        if block:
            return self._result(
                status="held", reason_code=block, role=role,
                desired_target=desired, actual_target=None, job_id=job_id,
                stage_id=stage_id, on_unavailable=on_unavailable)

        if override is not None:
            # 対応思考量を確認してから保存する (検証前に担当変更を保存しない。C-3)
            if not self._effort_supported(desired, cfg.get("effort")):
                return self._result(
                    status="held", reason_code="unsupported_effort", role=role,
                    desired_target=desired, actual_target=None, job_id=job_id,
                    stage_id=stage_id, on_unavailable=on_unavailable)
            self._save_job_override(job_id, role, override)

        attempts.append(desired)
        kind, payload = self._try_candidate(
            role=role, candidate_id=desired, effort=cfg.get("effort"),
            prompt=prompt, job_id=job_id, stage_id=stage_id, diff_id=diff_id,
            data_tags=data_tags, input_digest=input_digest)
        if kind == "ok":
            return self._succeed(role=role, desired=desired, actual=desired,
                                 answer=payload, job_id=job_id,
                                 stage_id=stage_id, attempts=attempts,
                                 on_unavailable=on_unavailable,
                                 input_digest=input_digest, diff_id=diff_id,
                                 start=start)
        if kind == "unknown":
            self._unknown[(job_id, role, body_digest(prompt))] = {
                "desired_target": desired, "actual_target": desired,
                "attempts": list(attempts)}
            return self._result(
                status="held", reason_code="unknown_result", role=role,
                desired_target=desired, actual_target=desired, job_id=job_id,
                stage_id=stage_id, attempts=attempts,
                on_unavailable=on_unavailable)
        if kind == "blocked":
            # 停止中は Muse へも引き渡さない (P0-08)。
            # 料金不明・未許可課金・送信未許可では外部へ自動代替しない。
            # on_unavailable="muse" の工程だけ Muse へ回す。
            # Muse へ回してよい拒否は、送信許可の未取得 (T13) だけ。認証失効・
            # 料金不明・同一性不明・承認拒否・ジャーナル異常・停止などは保留する
            # (P0-04/P0-08: 限定的な引渡しを他の理由へ拡張しない)。
            if on_unavailable == "muse" and payload == "send_not_approved" \
                    and not self._stop_reason():
                block = self._distinct_block(role, MUSE_TARGET, job_id)
                if not block:
                    return self._pending_host(
                        role=role, prompt=prompt, job_id=job_id,
                        stage_id=stage_id, input_digest=input_digest,
                        diff_id=diff_id, desired_target=desired,
                        attempts=attempts, on_unavailable=on_unavailable,
                        effort=cfg.get("effort"))
                payload = block
            return self._result(
                status="held", reason_code=payload, role=role,
                desired_target=desired, actual_target=None, job_id=job_id,
                stage_id=stage_id, attempts=attempts,
                on_unavailable=on_unavailable)

        # kind == "unavailable": 未送信が確実な利用不能 → on_unavailable 分岐
        reason_code = payload
        if on_unavailable in ("ask", "wait"):
            return self._result(
                status="held", reason_code=reason_code, role=role,
                desired_target=desired, actual_target=None, job_id=job_id,
                stage_id=stage_id, attempts=attempts,
                on_unavailable=on_unavailable)
        if on_unavailable == "muse":
            block = self._distinct_block(role, MUSE_TARGET, job_id)
            if block:
                return self._result(
                    status="held", reason_code=block,
                    role=role, desired_target=desired, actual_target=None,
                    job_id=job_id, stage_id=stage_id, attempts=attempts,
                    on_unavailable=on_unavailable)
            return self._pending_host(
                role=role, prompt=prompt, job_id=job_id, stage_id=stage_id,
                input_digest=input_digest, diff_id=diff_id,
                desired_target=desired, attempts=attempts,
                on_unavailable=on_unavailable, effort=cfg.get("effort"))

        # fallback: alternatives の順に各1回まで
        last_reason = reason_code
        for alt in cfg.get("alternatives") or ():
            if isinstance(alt, str):
                alt_target, alt_effort = alt, cfg.get("effort")
            elif isinstance(alt, dict):
                alt_target = str(alt.get("target") or "")
                alt_effort = alt.get("effort", cfg.get("effort"))
            else:
                continue
            if not alt_target or alt_target in attempts:
                continue
            if alt_target == MUSE_TARGET:
                block = self._distinct_block(role, alt_target, job_id)
                if block:
                    last_reason = block
                    continue
                return self._pending_host(
                    role=role, prompt=prompt, job_id=job_id,
                    stage_id=stage_id, input_digest=input_digest,
                    diff_id=diff_id, desired_target=desired,
                    attempts=attempts, on_unavailable=on_unavailable,
                    effort=alt_effort)
            if alt_target not in self._candidates():
                last_reason = "unknown_candidate"
                continue
            block = self._distinct_block(role, alt_target, job_id)
            if block:
                last_reason = block
                continue
            attempts.append(alt_target)
            kind, payload = self._try_candidate(
                role=role, candidate_id=alt_target, effort=alt_effort,
                prompt=prompt, job_id=job_id, stage_id=stage_id,
                diff_id=diff_id, data_tags=data_tags,
                input_digest=input_digest)
            if kind == "ok":
                return self._succeed(
                    role=role, desired=desired, actual=alt_target,
                    answer=payload, job_id=job_id, stage_id=stage_id,
                    attempts=attempts, on_unavailable=on_unavailable,
                    reason_code=reason_code,
                    input_digest=input_digest, diff_id=diff_id, start=start)
            if kind == "unknown":
                self._unknown[(job_id, role, body_digest(prompt))] = {
                    "desired_target": desired, "actual_target": alt_target,
                    "attempts": list(attempts)}
                return self._result(
                    status="held", reason_code="unknown_result", role=role,
                    desired_target=desired, actual_target=alt_target,
                    job_id=job_id, stage_id=stage_id, attempts=attempts,
                    on_unavailable=on_unavailable)
            if kind == "blocked":
                # 承認・許可・認証・停止による保留は、さらに別の候補へ進んでも
                # 解決しない。ここで止める (承認拒否の後に次候補へ進まない)。
                return self._result(
                    status="held", reason_code=payload, role=role,
                    desired_target=desired, actual_target=None, job_id=job_id,
                    stage_id=stage_id, attempts=attempts,
                    on_unavailable=on_unavailable)
            # unavailable の代替先は次候補へ (各1回まで)
            last_reason = payload
        return self._result(
            status="held", reason_code="fallback_exhausted", role=role,
            desired_target=desired, actual_target=None, job_id=job_id,
            stage_id=stage_id, attempts=attempts,
            on_unavailable=on_unavailable)

    def _succeed(self, *, role: str, desired: str, actual: str, answer: str,
                 job_id: str, stage_id: str, attempts: list,
                 on_unavailable: str, reason_code: str = "",
                 input_digest: str = "", diff_id: str = "",
                 start: dict | None = None) -> dict:
        answer_ref = f"ans-{job_id}-{stage_id}"
        if role in CORE_ROLES:
            # 実担当と完了記録は同じ排他更新で保存する。開始時の親工程と
            # 現在の正本が食い違う遅延結果は完了にしない (C-3)。
            done: dict = {}
            recorded = self._record_stage_done(
                job_id, role, actual, input_digest=input_digest,
                diff_id=diff_id, start=start, out=done)
            answer_ref = str(done.get("completion_id") or answer_ref)
            if not recorded:
                return self._result(
                    status="held", reason_code="stale_parent_late_result",
                    role=role, desired_target=desired, actual_target=None,
                    job_id=job_id, stage_id=stage_id, attempts=attempts,
                    on_unavailable=on_unavailable)
            if role == "implementation":
                self._implementation_actual[str(job_id)] = str(actual)
        return self._result(
            status="ok", reason_code=reason_code, role=role,
            desired_target=desired, actual_target=actual, job_id=job_id,
            stage_id=stage_id, answer=answer, answer_ref=answer_ref,
            attempts=attempts, on_unavailable=on_unavailable)

    # --- ホスト結果の受領 --------------------------------------------------
    def resume_host_result(self, request_id: str, answer: str, *,
                           job_id: str | None = None,
                           stage_id: str | None = None,
                           input_digest: str | None = None) -> dict:
        """Muse の結果を受け取る。再開は外部実行を一切しない (記録の更新だけ)。

        pending → completed を排他的な条件付き更新で行う。空回答・別の利用者・
        旧VM世代・旧設定版・期限切れ・別工程・古い入力は拒否し、消費しない。

        返却値の契約: 回答本文はこの戻り値の ``answer`` で受け取る
        (``answer_available=True``、``answer_ref`` は完了記録ID)。ここで受け取らな
        かった本文は、後の ``run_pipeline`` の再利用結果からは再取得できない
        (``answer=None``)。監査ログ・完了記録に本文は残さない。"""
        request_id = str(request_id)
        now = float(self._now_fn())
        text = answer if isinstance(answer, str) else ""

        completion_ref: dict = {}

        def receive(data):
            requests = data.setdefault("requests", {})
            rec = requests.get(request_id)
            if not isinstance(rec, dict):
                return "unknown_request", None
            if (job_id is not None and str(job_id) != rec["job_id"]) \
                    or (stage_id is not None
                        and str(stage_id) != rec["stage_id"]) \
                    or (input_digest is not None
                        and str(input_digest) != rec["input_digest"]):
                return "request_mismatch", rec
            if str(rec.get("user_id", "")) != self.user_id:
                return "request_user_mismatch", rec
            if rec.get("vm_id") and self.vm_id \
                    and rec.get("vm_id") != self.vm_id:
                return "request_vm_mismatch", rec
            if rec.get("vm_generation") != self.vm_generation:
                return "request_vm_mismatch", rec
            if rec.get("state") == "completed":
                return "duplicate_result", rec
            if rec.get("state") == "superseded":
                return "request_superseded", rec
            expires_at = rec.get("expires_at")
            if rec.get("state") != "pending" or (
                    expires_at is not None and now > float(expires_at)):
                rec["state"] = "expired"
                return "request_expired", rec
            if rec.get("revision") != self.revision:
                return "request_revision_mismatch", rec
            if not text.strip():
                return "empty_answer", rec
            blocker = self._earlier_stage_blocker(rec["job_id"], rec["role"], data)
            if blocker:
                return blocker, rec
            if rec["role"] in CORE_ROLES:
                started = rec.get("start_parents")
                current_stages = (data.get("completed_stages") or {}).get(
                    rec["job_id"]) or {}
                if not isinstance(started, dict) \
                        or self._parents_changed(started, current_stages):
                    # 発行後に上流が再発行された遅延結果。完了にせず記録だけ残す。
                    rec["state"] = "stale"
                    data.setdefault("late_results", []).append({
                        "job_id": rec["job_id"], "role": rec["role"],
                        "request_id": request_id, "reason": "stale_parent",
                        "at": now})
                    return "stale_parent_late_result", rec
            rec["state"] = "completed"
            rec["completed_at"] = now
            job_stages = data.setdefault("completed_stages", {}).setdefault(
                rec["job_id"], {})
            parent_ids = {}
            if rec["role"] in CORE_ROLES:
                idx = CORE_ROLES.index(rec["role"])
                for earlier_role in CORE_ROLES[:idx]:
                    prev = job_stages.get(earlier_role)
                    if isinstance(prev, dict):
                        parent_ids[earlier_role] = prev.get("completion_id")
                for later in CORE_ROLES[idx + 1:]:
                    job_stages.pop(later, None)
            data["seq"] = int(data.get("seq") or 0) + 1
            completion_ref["id"] = (
                f"cmp-{rec['job_id']}-{rec['role']}-{data['seq']}")
            job_stages[rec["role"]] = {
                    "completion_id": completion_ref["id"],
                    "actual_target": MUSE_TARGET,
                    "model": "",
                    "connection": "",
                    "parent_completed_ids": parent_ids,
                    "seq": data["seq"],
                    "revision": rec.get("revision"),
                    "input_digest": rec.get("input_digest"),
                    "diff_id": rec.get("diff_id"),
                    "issue_no": rec.get("issue_no"),
                    "completed_at": now,
                    "user_id": self.user_id,
                    "vm_id": self.vm_id,
                    "vm_generation": self.vm_generation,
                }
            if rec["role"] == "implementation":
                # 実際の担当を永続化する (再起動後の独立レビュー判定に使う)
                data.setdefault("actuals", {})[rec["job_id"]] = MUSE_TARGET
            return "ok", rec

        code, record = self._pending_update(receive)
        if code == "unknown_request":
            return self._result(
                status="held", reason_code="unknown_request", role="",
                desired_target=None, actual_target=None,
                job_id=str(job_id or ""), stage_id=str(stage_id or ""))
        role, rec_job, rec_stage = (record["role"], record["job_id"],
                                    record["stage_id"])
        if code != "ok":
            actual = MUSE_TARGET if code == "duplicate_result" else None
            return self._result(
                status="held", reason_code=code, role=role,
                desired_target=record["desired_target"], actual_target=actual,
                job_id=rec_job, stage_id=rec_stage)
        if role == "implementation":
            self._implementation_actual[str(rec_job)] = MUSE_TARGET
        return self._result(
            status="ok", reason_code="", role=role,
            desired_target=record["desired_target"],
            actual_target=MUSE_TARGET, job_id=rec_job, stage_id=rec_stage,
            answer=str(answer),
            answer_ref=str(completion_ref.get("id")
                           or f"ans-{rec_job}-{rec_stage}"))

    # --- 3工程パイプライン -------------------------------------------------
    def _reusable_completed_stage(self, job_id: str, role: str, prompt: str,
                                  input_digest: str, diff_id: str) -> dict | None:
        """完了記録・入力・親完了ID・設定版・差分IDがすべて一致するときだけ返す。"""
        if self._stop_reason():
            return None
        if (job_id, role, body_digest(prompt)) in self._unknown:
            return None
        try:
            data = self._pending_snapshot()
        except Exception:
            return None
        completed_map = (data.get("completed_stages") or {}).get(job_id) or {}
        rec = completed_map.get(role)
        if not self._completion_valid(rec, role, completed_map):
            return None
        forms = stage_input_digest_forms(role, prompt, diff_id)
        accepted = set(forms) if str(input_digest) in forms \
            else {str(input_digest)}
        if str(rec.get("input_digest") or "") not in accepted:
            return None
        if str(rec.get("diff_id") or "") != str(diff_id or ""):
            return None
        done_seq = int(rec.get("seq") or 0)
        for req in (data.get("requests") or {}).values():
            if not isinstance(req, dict) \
                    or req.get("job_id") != job_id \
                    or req.get("role") != role \
                    or str(req.get("user_id", "")) != self.user_id \
                    or req.get("vm_generation") != self.vm_generation \
                    or (req.get("vm_id") and self.vm_id
                        and req.get("vm_id") != self.vm_id):
                continue
            if int(req.get("seq") or 0) > done_seq \
                    and req.get("state") in ("pending", "expired", "superseded"):
                return None
        if self._earlier_stage_blocker(
                job_id, role, data, require_completed=True) is not None:
            return None
        if self.journal is not None:
            try:
                unresolved = self.journal.unresolved()
            except Exception:
                return None
            prefix = self._journal_prefix(job_id, role)
            if any(k.startswith(prefix) for k in unresolved):
                return None
        return rec

    def run_pipeline(self, prompts: dict, job_id: str,
                     diff_id: str = "") -> dict:
        """3工程 (design → implementation → review) を順に進める。

        返却値の契約 (回答本文の受け取り):

        * 回答本文は、resume 時 (``resume_host_result`` の戻り値) または新規実行
          完了時に受け取る。新規実行で最終工程まで完了した場合は、最上位の
          ``answer`` に本文、``answer_available=True``。
        * 完了済み工程の再利用 (``reason_code="reused_completed"``) では本文を
          再取得できない。その工程と、最終工程が再利用の最上位は
          ``answer=None``、``answer_available=False`` で、``answer_ref`` に
          非機密な参照ID (完了記録ID) を返す。空文字 ``""`` は「本文が本当に
          空だった」場合にだけ使い、再取得不可とは区別する。再利用でも実LLMへ
          再送しない。
        * 監査ログ・完了記録に回答本文は残さない。``answer_ref`` は
          job_id・工程・連番から作る識別子で、本文や本文のハッシュを含まない。
        * 未完了 (held 等) の最上位は ``answer=None``、``answer_available=False``、
          ``answer_ref=""``。
        """
        stages: dict[str, dict] = {}
        status, reason_code = "ok", ""
        job_id = str(job_id)
        prior_reexecuted = False
        for role in CORE_ROLES:
            prompt = (prompts or {}).get(role)
            if prompt is None:
                result = self._result(
                    status="held", reason_code="missing_prompt", role=role,
                    desired_target=None, actual_target=None,
                    job_id=job_id, stage_id=role)
                stages[role] = result
                status, reason_code = result["status"], result["reason_code"]
                break
            stage_diff = diff_id if role == "review" else ""
            digest = stage_input_digest(role, str(prompt), stage_diff)
            if not prior_reexecuted:
                reused = self._reusable_completed_stage(
                    job_id, role, str(prompt), digest, stage_diff)
                if reused is not None:
                    stages[role] = self._result(
                        status="ok", reason_code="reused_completed",
                        role=role,
                        desired_target=str(reused.get("actual_target") or ""),
                        actual_target=str(reused.get("actual_target") or ""),
                        job_id=job_id, stage_id=role,
                        # 完了済み再利用: 本文は保存していないため取得不可。
                        answer=None,
                        answer_ref=str(reused.get("completion_id")
                                       or f"cmp-{job_id}-{role}"))
                    continue
            result = self.run_stage(
                role, str(prompt), job_id=job_id, stage_id=role,
                input_digest=digest,
                diff_id=stage_diff,
                require_prior_completed=True)
            stages[role] = result
            if result["status"] != "ok":
                # 前工程が保留・失敗なら後続を呼ばない。
                status, reason_code = result["status"], result["reason_code"]
                break
            prior_reexecuted = True
        final = stages.get(CORE_ROLES[-1]) if status == "ok" else None
        final = final or {}
        answer = final.get("answer")
        return {
            "status": status, "reason_code": reason_code,
            "job_id": job_id, "revision": self.revision,
            "stages": stages, "results": list(stages.values()),
            "answer": answer, "answer_available": answer is not None,
            "answer_ref": str(final.get("answer_ref") or ""),
        }


__all__ = ["CORE_ROLES", "MUSE_TARGET", "StageWorkflow", "stage_input_digest",
           "stage_input_digest_forms"]
