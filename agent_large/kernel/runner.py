"""KRN-05 二相冪等ランナー。

input_version 指紋で重複実行を防ぎ、外部効果は
intent（意図記録・先行コミット）→ 実行 → confirm/reconcile（照合）の二相。
成否不明（unknown/intent残留）は再実行せず、reconcile で外部状態と照合する。
"""
from __future__ import annotations

import json
import time

from agent_large.contracts.types import canonical, sha256_hex
from agent_large.kernel.ledger import KernelError, Ledger, Lease
from agent_large.safety.enforce import check_before_effect


class UnknownOutcome(KernelError):
    """効果が適用されたか不明。effect_fn がこれを投げたら unknown になる。"""


class DefinitiveFailure(KernelError):
    """効果が適用されていないことが確定した失敗。再試行可能。"""


def compute_input_version(payload) -> str:
    """入力状態の指紋。dict/list は正規化JSONのSHA-256、文字列はそのまま使う。"""
    if isinstance(payload, str):
        return payload
    return sha256_hex(canonical(payload))


def effect_key(task_id: str, input_version: str) -> str:
    return sha256_hex(canonical({"task_id": task_id,
                                  "input_version": input_version}))


class TwoPhaseRunner:
    def __init__(self, ledger: Ledger, clock=time.time):
        self.ledger = ledger
        self._clock = clock

    # -- 照会 ---------------------------------------------------------------
    def get_effect(self, task_id: str, input_version) -> dict | None:
        version = compute_input_version(input_version)
        key = effect_key(task_id, version)
        with self.ledger._read_conn() as conn:
            row = conn.execute("SELECT * FROM effects WHERE effect_key=?",
                               (key,)).fetchone()
        return self._row(row) if row else None

    def list_effects(self, status: str | None = None) -> list[dict]:
        with self.ledger._read_conn() as conn:
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM effects ORDER BY created_at, effect_key").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM effects WHERE status=? "
                    "ORDER BY created_at, effect_key", (status,)).fetchall()
        return [self._row(r) for r in rows]

    @staticmethod
    def _row(row) -> dict:
        d = dict(row)
        d["result"] = json.loads(d["result"]) if d["result"] else None
        return d

    # -- 二相実行 -------------------------------------------------------------
    def run(self, task_id: str, input_version, effect_fn, *,
            lease: Lease | None = None, gate_action=None, external_effect: bool = False,
            approval_store=None, approval_token: str = "", gate_config=None) -> dict:
        """効果を最大1回だけ実行する。

        返り値 status:
        - confirmed: 今回実行して確定
        - duplicate_confirmed: 同一指紋で確定済み（effect_fn は呼ばない）
        - unknown: 成否不明（effect_fn が例外/UnknownOutcome）。再実行しない
        - needs_reconcile: intent/unknown が残留。effect_fn は呼ばず照合を促す
        DefinitiveFailure のみ例外として伝播し、status=failed で再試行可能。

        外部効果(external_effect=True、または gate_action 指定)は実行直前に共通ゲートを通す。
        - gate_required: 外部効果なのに gate_action が無い / gate_hold: 承認待ち /
          gate_denied: 禁止。いずれも effect_fn を呼ばず intent も書かない(executed=False)。
        - 両方未指定のローカル実行は従来どおり。
        """
        allowed, gate_status, gate_result = check_before_effect(
            gate_action, external_effect=external_effect, store=approval_store,
            token=approval_token, config=gate_config, now=float(self._clock()))
        if not allowed:
            return {"status": gate_status, "executed": False, "task_id": task_id,
                    "reason": gate_result.reason if gate_result else "gate_action required"}
        version = compute_input_version(input_version)
        key = effect_key(task_id, version)
        now = float(self._clock())

        # Phase 1: intent を先行コミット（実行前に意図を残す）
        with self.ledger._write_txn() as conn:
            if lease is not None:
                self.ledger._validate_lease(conn, lease)
            row = conn.execute("SELECT * FROM effects WHERE effect_key=?",
                               (key,)).fetchone()
            if row is not None:
                status = row["status"]
                if status == "confirmed":
                    return self._row(row) | {"status": "duplicate_confirmed",
                                              "executed": False}
                if status in ("intent", "unknown"):
                    return self._row(row) | {"status": "needs_reconcile",
                                              "executed": False}
                # failed（未適用が確定）だけ再試行を許可する
                conn.execute(
                    "UPDATE effects SET status='intent', result=NULL,"
                    " attempts=attempts+1, epoch=?, updated_at=?"
                    " WHERE effect_key=?",
                    (lease.epoch if lease else 0, now, key))
            else:
                conn.execute(
                    "INSERT INTO effects(effect_key,task_id,input_version,status,"
                    "result,attempts,epoch,created_at,updated_at)"
                    " VALUES(?,?,?,'intent',NULL,1,?,?,?)",
                    (key, task_id, version, lease.epoch if lease else 0, now, now))
            self.ledger._append_event(
                conn, "KRN-05", "effect_intent", task_id,
                epoch=lease.epoch if lease else 0,
                payload={"effect_key": key, "input_version": version})

        # Phase 2: 実行（トランザクション外。外部効果はここで起きる）
        try:
            result = effect_fn()
        except DefinitiveFailure:
            self._set_status(key, "failed", task_id, lease,
                             {"error": "definitive_failure"})
            raise
        except BaseException as exc:  # 成否不明: 再実行せず unknown に倒す
            self._set_status(key, "unknown", task_id, lease,
                             {"error": type(exc).__name__})
            record = self.get_effect(task_id, version)
            return record | {"executed": True}
        try:
            result_json = json.dumps(result, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            self._set_status(key, "unknown", task_id, lease,
                             {"error": "result_not_jsonable"})
            return self.get_effect(task_id, version) | {"executed": True}

        # Phase 3: confirm（世代を再検証。旧世代なら変更0で拒否し intent が残る）
        with self.ledger._write_txn() as conn:
            if lease is not None:
                self.ledger._validate_lease(conn, lease)
            conn.execute(
                "UPDATE effects SET status='confirmed', result=?, updated_at=?"
                " WHERE effect_key=? AND status='intent'",
                (result_json, float(self._clock()), key))
            self.ledger._append_event(
                conn, "KRN-05", "effect_confirmed", task_id,
                epoch=lease.epoch if lease else 0,
                payload={"effect_key": key, "input_version": version})
        return self.get_effect(task_id, version) | {"executed": True}

    def _set_status(self, key, status, task_id, lease, detail) -> None:
        with self.ledger._write_txn() as conn:
            conn.execute(
                "UPDATE effects SET status=?, updated_at=? WHERE effect_key=?",
                (status, float(self._clock()), key))
            self.ledger._append_event(
                conn, "KRN-05", f"effect_{status}", task_id,
                epoch=lease.epoch if lease else 0,
                payload={"effect_key": key, **detail})

    def reconcile(self, task_id: str, input_version, check_fn, *,
                  lease: Lease | None = None) -> dict:
        """成否不明の効果を外部状態と照合する（再実行はしない）。

        check_fn() -> bool | (bool, result)
          True : 適用済みだった -> confirmed に確定
          False: 未適用が確定 -> failed（次回 run で再試行可能）
        confirmed/failed 済みへの照合は冪等に現状を返す。
        """
        version = compute_input_version(input_version)
        key = effect_key(task_id, version)
        current = self.get_effect(task_id, version)
        if current is None:
            raise KernelError(f"照合対象の効果がない: {task_id} {version}")
        if current["status"] in ("confirmed", "failed"):
            return current | {"reconciled": False}
        outcome = check_fn()
        if isinstance(outcome, tuple):
            applied, result = outcome
        else:
            applied, result = bool(outcome), None
        new_status = "confirmed" if applied else "failed"
        with self.ledger._write_txn() as conn:
            if lease is not None:
                self.ledger._validate_lease(conn, lease)
            conn.execute(
                "UPDATE effects SET status=?, result=?, updated_at=?"
                " WHERE effect_key=? AND status IN ('intent','unknown')",
                (new_status,
                 json.dumps(result, ensure_ascii=False, sort_keys=True)
                 if result is not None else None,
                 float(self._clock()), key))
            self.ledger._append_event(
                conn, "KRN-05", "effect_reconciled", task_id,
                epoch=lease.epoch if lease else 0,
                payload={"effect_key": key, "applied": applied,
                         "status": new_status})
        return self.get_effect(task_id, version) | {"reconciled": True}
