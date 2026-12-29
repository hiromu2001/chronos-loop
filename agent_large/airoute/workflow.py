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
import hashlib
import json
import time
from typing import Any, Callable

from .adapters import (DefinitiveUnavailable, ExecutorResult,
                       UnknownResultError, _normalize_executor_result)

try:  # profile.py (並行実装) の定数・同一判定があれば使う。無ければ設計書の値。
    from .profile import CORE_ROLES as _PROFILE_CORE_ROLES
    from .profile import MUSE_TARGET as _PROFILE_MUSE_TARGET
    from .profile import same_model as _profile_same_model
except Exception:  # pragma: no cover - profile 未配置時
    _PROFILE_CORE_ROLES = None
    _PROFILE_MUSE_TARGET = None
    _profile_same_model = None

MUSE_TARGET = _PROFILE_MUSE_TARGET if isinstance(_PROFILE_MUSE_TARGET, str) \
    and _PROFILE_MUSE_TARGET else "@muse"
CORE_ROLES = tuple(_PROFILE_CORE_ROLES) if _PROFILE_CORE_ROLES else (
    "design", "implementation", "review")

# 代替してはいけない runtime 状態 (送信済みかもしれない)
_NO_FALLBACK_STATUSES = ("unknown_result", "pending_host")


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
                 now_fn: Callable | None = None):
        self.profile = profile if isinstance(profile, dict) else {}
        self.executors: dict[str, Callable] = dict(executors or {})
        self.runtime = runtime  # None = 状態ゲートなし / dict = ready のみ実行
        self.host = host
        self.audit: list = audit if audit is not None else []
        # 保留記録の永続化先 (ProfileStore か dict)。None ならメモリのみ。
        self.pending_store = pending_store
        # send 許可のある接続ID (候補IDでも可) の集合、または判定関数。
        # 既定は空 = 外部へ送らない (fail closed)。
        self.send_approved = send_approved
        # 実行ファイル同一性の照合。False なら binary_changed。
        self.identity_check = identity_check
        self._now_fn = now_fn or time.time
        self._pending: dict[str, dict] = {}       # request_id -> 依頼レコード
        self._implementation_actual: dict[str, str] = {}  # job_id -> candidate
        self._implementation_actual_default: str | None = None
        self._unknown: dict[tuple[str, str], dict] = {}  # (job,stage)->記録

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
        cand = self._candidates().get(candidate_id)
        if isinstance(cand, dict):
            return str(cand.get("connection") or "")
        return ""

    def _candidate_model(self, candidate_id: str) -> str:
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
        if self.runtime is None:
            return "ready"
        value = self.runtime.get(candidate_id)
        if value is None:
            conn_id = self._candidate_connection(candidate_id)
            if conn_id:
                value = self.runtime.get(conn_id)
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
        """実装工程の実際の担当を記録する (独立レビュー判定用)。"""
        if job_id is not None:
            self._implementation_actual[str(job_id)] = str(candidate)
        else:
            self._implementation_actual_default = str(candidate)

    def _implementation_actual_for(self, job_id: str) -> str | None:
        if str(job_id) in self._implementation_actual:
            return self._implementation_actual[str(job_id)]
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
                job_id: str, stage_id: str, answer: str = "",
                request: dict | None = None, attempts: list | None = None,
                on_unavailable: str = "",
                handoff: dict | None = None) -> dict:
        result = {
            "status": status, "reason_code": reason_code, "role": role,
            "desired_target": desired_target, "actual_target": actual_target,
            "answer": answer, "request": request, "revision": self.revision,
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
    def _pending_load(self) -> dict:
        store = self.pending_store
        if store is None:
            return {}
        if isinstance(store, dict):
            requests = store.get("requests")
            return dict(requests) if isinstance(requests, dict) else {}
        data = store.load_pending() or {}
        requests = data.get("requests")
        return dict(requests) if isinstance(requests, dict) else {}

    def _pending_save_record(self, record: dict) -> None:
        store = self.pending_store
        if store is None:
            return
        # プロンプト本文は保存しない (ダイジェストだけ)。
        persisted = {k: v for k, v in record.items() if k != "prompt"}
        requests = self._pending_load()
        requests[record["request_id"]] = persisted
        if isinstance(store, dict):
            store["requests"] = requests
        else:
            store.save_pending({"requests": requests})

    def _pending_host(self, *, role: str, prompt: str, job_id: str,
                      stage_id: str, input_digest: str, diff_id: str,
                      desired_target: str | None, attempts: list,
                      on_unavailable: str, effort: Any = None) -> dict:
        request_id = "req-" + hashlib.sha256(json.dumps(
            [job_id, stage_id, self.revision, input_digest, role,
             desired_target, MUSE_TARGET],
            ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:32]
        now = float(self._now_fn())
        record = self._pending.get(request_id)
        if record is None:
            persisted = self._pending_load().get(request_id)
            if isinstance(persisted, dict) and \
                    persisted.get("state") == "pending" and \
                    float(persisted.get("expires_at") or 0) >= now:
                record = {**persisted, "prompt": prompt}
            else:
                record = {
                    "request_id": request_id, "job_id": job_id,
                    "stage_id": stage_id, "role": role,
                    "revision": self.revision,
                    "input_digest": input_digest,
                    "prompt_digest": hashlib.sha256(
                        prompt.encode("utf-8")).hexdigest(),
                    "diff_id": diff_id, "desired_target": desired_target,
                    "target": MUSE_TARGET, "prompt": prompt,
                    "effort": effort, "state": "pending",
                    "created_at": now,
                    "expires_at": now + self.PENDING_TTL_SECONDS,
                }
                self._pending_save_record(record)
            self._pending[request_id] = record
        request = {k: record.get(k) for k in
                   ("request_id", "job_id", "stage_id", "role", "revision",
                    "input_digest", "diff_id", "desired_target", "target",
                    "prompt")}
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

    def _send_approved(self, candidate_id: str) -> bool:
        approved = self.send_approved
        if approved is None:
            return False
        conn_id = self._candidate_connection(candidate_id)
        if callable(approved):
            try:
                return bool(approved(conn_id or candidate_id))
            except Exception:
                return False
        approved_set = {str(a) for a in approved}
        return candidate_id in approved_set or conn_id in approved_set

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

    def _try_candidate(self, *, role: str, candidate_id: str, effort: Any,
                       prompt: str, job_id: str, stage_id: str,
                       diff_id: str) -> tuple[str, Any]:
        """候補を1回だけ試す。

        戻り値 (kind, payload):
          ("ok", answer) / ("unavailable", reason_code) 未送信で代替可 /
          ("unknown", reason_code) 送信後不明で代替不可 /
          ("blocked", reason_code) 課金等で代替不可の保留
        """
        cand = self._candidates().get(candidate_id)
        conn = self._connections().get(self._candidate_connection(candidate_id))
        if (isinstance(cand, dict) and cand.get("enabled") is False) or \
                (isinstance(conn, dict) and conn.get("enabled") is False):
            # 利用停止は即時反映。未送信の利用不能として代替分岐に乗せる。
            return "unavailable", "disabled"
        billing_block = self._billing_block(candidate_id)
        if billing_block:
            return "blocked", billing_block
        status = self._runtime_status(candidate_id)
        if status != "ready":
            if status in _NO_FALLBACK_STATUSES:
                return "unknown", status
            return "unavailable", status
        if not self._send_approved(candidate_id):
            # send 許可なし。代替経由でもほかの外部AIへは送らない。
            return "blocked", "send_not_approved"
        if self.identity_check is not None:
            try:
                identical = self.identity_check(candidate_id)
            except Exception:
                identical = False
            if identical is False:
                # まだ送っていないので代替してよい
                return "unavailable", "binary_changed"
        executor = self.executors.get(candidate_id)
        if executor is None:
            return "unavailable", "executor_missing"
        spec = self._spec_dict(role=role, candidate_id=candidate_id,
                               effort=effort, job_id=job_id,
                               stage_id=stage_id, diff_id=diff_id)
        try:
            raw = executor(spec, prompt)
        except DefinitiveUnavailable as exc:
            if exc.sent:
                return "unknown", "unknown_result"
            return "unavailable", exc.reason_code
        except UnknownResultError:
            return "unknown", "unknown_result"
        except Exception as exc:
            # 既存 Router の RateLimitError は未送信の上限拒否として扱う。
            # それ以外の汎用例外は送信後不明とみなし代替しない。
            if type(exc).__name__ == "RateLimitError":
                return "unavailable", "limited"
            return "unknown", "unknown_result"
        result: ExecutorResult = _normalize_executor_result(raw)
        if result.ok:
            return "ok", result.answer
        if result.unknown or result.sent:
            return "unknown", result.reason_code or "unknown_result"
        return "unavailable", result.reason_code or "unavailable"

    # --- 工程実行 ----------------------------------------------------------
    def run_stage(self, role: str, prompt: str, *, job_id: str,
                  stage_id: str | None = None, input_digest: str = "",
                  override: Any = None, diff_id: str = "") -> dict:
        stage_id = str(stage_id) if stage_id is not None else str(role)
        job_id = str(job_id)
        roles = self._roles()
        if role not in roles:
            # 未知工程は judge_chain 等へ流さず実行0回で保留 (設計 §4.2-4)。
            return self._result(
                status="held", reason_code="unknown_role", role=role,
                desired_target=None, actual_target=None,
                job_id=job_id, stage_id=stage_id)
        prior_unknown = self._unknown.get((job_id, stage_id))
        if prior_unknown is not None:
            # 送信後結果不明の同一ジョブ・工程は照合まで再送・代替しない。
            return self._result(
                status="held", reason_code="unknown_result", role=role,
                desired_target=prior_unknown["desired_target"],
                actual_target=prior_unknown["actual_target"],
                job_id=job_id, stage_id=stage_id,
                attempts=list(prior_unknown["attempts"]))
        cfg = copy.deepcopy(roles[role]) if isinstance(roles[role], dict) else {}
        if cfg.get("enabled") is False and override is None:
            # 追加工程は明示的に有効化したときだけ呼ぶ (設計 §3)。
            return self._result(
                status="held", reason_code="role_disabled", role=role,
                desired_target=str(cfg["target"]) if cfg.get("target") else None,
                actual_target=None, job_id=job_id, stage_id=stage_id)
        if override is not None:
            # 今回限りの変更。profile 本体は書き換えない。
            if isinstance(override, str):
                cfg["target"] = override
            elif isinstance(override, dict):
                cfg.update(copy.deepcopy(override))
        desired = cfg.get("target")
        desired = str(desired) if desired else None
        on_unavailable = str(cfg.get("on_unavailable") or "ask")
        if on_unavailable not in ("ask", "wait", "fallback", "muse"):
            on_unavailable = "ask"
        if role == "review" and diff_id and diff_id not in prompt:
            prompt = f"{prompt}\n[diff_id: {diff_id}]"
        attempts: list[str] = []

        if desired is None:
            return self._result(
                status="held", reason_code="unassigned", role=role,
                desired_target=None, actual_target=None, job_id=job_id,
                stage_id=stage_id, on_unavailable=on_unavailable)

        if desired == MUSE_TARGET:
            block = self._distinct_block(role, desired, job_id)
            if block:
                return self._result(
                    status="held", reason_code=block,
                    role=role, desired_target=desired, actual_target=None,
                    job_id=job_id, stage_id=stage_id,
                    on_unavailable=on_unavailable)
            return self._pending_host(
                role=role, prompt=prompt, job_id=job_id, stage_id=stage_id,
                input_digest=input_digest, diff_id=diff_id,
                desired_target=desired, attempts=attempts,
                on_unavailable=on_unavailable, effort=cfg.get("effort"))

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

        attempts.append(desired)
        kind, payload = self._try_candidate(
            role=role, candidate_id=desired, effort=cfg.get("effort"),
            prompt=prompt, job_id=job_id, stage_id=stage_id, diff_id=diff_id)
        if kind == "ok":
            return self._succeed(role=role, desired=desired, actual=desired,
                                 answer=payload, job_id=job_id,
                                 stage_id=stage_id, attempts=attempts,
                                 on_unavailable=on_unavailable)
        if kind == "unknown":
            self._unknown[(job_id, stage_id)] = {
                "desired_target": desired, "actual_target": desired,
                "attempts": list(attempts)}
            return self._result(
                status="held", reason_code="unknown_result", role=role,
                desired_target=desired, actual_target=desired, job_id=job_id,
                stage_id=stage_id, attempts=attempts,
                on_unavailable=on_unavailable)
        if kind == "blocked":
            # 料金不明・未許可課金・送信未許可では外部へ自動代替しない。
            # on_unavailable="muse" の工程だけ Muse へ回す
            # (外部送信も課金もしないため)。
            if on_unavailable == "muse":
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
                diff_id=diff_id)
            if kind == "ok":
                return self._succeed(
                    role=role, desired=desired, actual=alt_target,
                    answer=payload, job_id=job_id, stage_id=stage_id,
                    attempts=attempts, on_unavailable=on_unavailable,
                    reason_code=reason_code)
            if kind == "unknown":
                self._unknown[(job_id, stage_id)] = {
                    "desired_target": desired, "actual_target": alt_target,
                    "attempts": list(attempts)}
                return self._result(
                    status="held", reason_code="unknown_result", role=role,
                    desired_target=desired, actual_target=alt_target,
                    job_id=job_id, stage_id=stage_id, attempts=attempts,
                    on_unavailable=on_unavailable)
            # blocked / unavailable の代替先は次候補へ (各1回まで)
            last_reason = payload
        return self._result(
            status="held", reason_code="fallback_exhausted", role=role,
            desired_target=desired, actual_target=None, job_id=job_id,
            stage_id=stage_id, attempts=attempts,
            on_unavailable=on_unavailable)

    def _succeed(self, *, role: str, desired: str, actual: str, answer: str,
                 job_id: str, stage_id: str, attempts: list,
                 on_unavailable: str, reason_code: str = "") -> dict:
        if role == "implementation":
            self.set_implementation_actual(actual, job_id=job_id)
        return self._result(
            status="ok", reason_code=reason_code, role=role,
            desired_target=desired, actual_target=actual, job_id=job_id,
            stage_id=stage_id, answer=answer, attempts=attempts,
            on_unavailable=on_unavailable)

    # --- ホスト結果の受領 --------------------------------------------------
    def resume_host_result(self, request_id: str, answer: str, *,
                           job_id: str | None = None,
                           stage_id: str | None = None,
                           input_digest: str | None = None) -> dict:
        record = self._pending.get(str(request_id))
        if record is None:
            persisted = self._pending_load().get(str(request_id))
            if isinstance(persisted, dict):
                record = dict(persisted)
                self._pending[str(request_id)] = record
        if record is None:
            return self._result(
                status="held", reason_code="unknown_request", role="",
                desired_target=None, actual_target=None,
                job_id=str(job_id or ""), stage_id=str(stage_id or ""))
        role, rec_job, rec_stage = record["role"], record["job_id"], record["stage_id"]
        mismatch = (
            (job_id is not None and str(job_id) != rec_job)
            or (stage_id is not None and str(stage_id) != rec_stage)
            or (input_digest is not None
                and str(input_digest) != record["input_digest"]))
        if mismatch:
            # 別人・別工程・古い入力の結果は受け取らない (消費もしない)。
            return self._result(
                status="held", reason_code="request_mismatch", role=role,
                desired_target=record["desired_target"], actual_target=None,
                job_id=rec_job, stage_id=rec_stage)
        if record["state"] == "completed":
            return self._result(
                status="held", reason_code="duplicate_result", role=role,
                desired_target=record["desired_target"],
                actual_target=MUSE_TARGET, job_id=rec_job, stage_id=rec_stage)
        expires_at = record.get("expires_at")
        if record["state"] != "pending" or (
                expires_at is not None
                and float(self._now_fn()) > float(expires_at)):
            record["state"] = "expired"
            self._pending_save_record(record)
            return self._result(
                status="held", reason_code="request_expired", role=role,
                desired_target=record["desired_target"], actual_target=None,
                job_id=rec_job, stage_id=rec_stage)
        record["state"] = "completed"
        self._pending_save_record(record)
        if role == "implementation":
            self.set_implementation_actual(MUSE_TARGET, job_id=rec_job)
        return self._result(
            status="ok", reason_code="", role=role,
            desired_target=record["desired_target"],
            actual_target=MUSE_TARGET, job_id=rec_job, stage_id=rec_stage,
            answer=str(answer))

    # --- 3工程パイプライン -------------------------------------------------
    def run_pipeline(self, prompts: dict, job_id: str,
                     diff_id: str = "") -> dict:
        stages: dict[str, dict] = {}
        status, reason_code = "ok", ""
        for role in CORE_ROLES:
            prompt = (prompts or {}).get(role)
            if prompt is None:
                result = self._result(
                    status="held", reason_code="missing_prompt", role=role,
                    desired_target=None, actual_target=None,
                    job_id=str(job_id), stage_id=role)
                stages[role] = result
                status, reason_code = result["status"], result["reason_code"]
                break
            digest = hashlib.sha256(
                f"{role}\n{prompt}\n{diff_id if role == 'review' else ''}"
                .encode("utf-8")).hexdigest()
            result = self.run_stage(
                role, str(prompt), job_id=str(job_id), stage_id=role,
                input_digest=digest,
                diff_id=diff_id if role == "review" else "")
            stages[role] = result
            if result["status"] != "ok":
                # 前工程が保留・失敗なら後続を呼ばない。
                status, reason_code = result["status"], result["reason_code"]
                break
        return {
            "status": status, "reason_code": reason_code,
            "job_id": str(job_id), "revision": self.revision,
            "stages": stages, "results": list(stages.values()),
            "answer": stages[CORE_ROLES[-1]]["answer"]
                      if status == "ok" and CORE_ROLES[-1] in stages else "",
        }


__all__ = ["CORE_ROLES", "MUSE_TARGET", "StageWorkflow"]
