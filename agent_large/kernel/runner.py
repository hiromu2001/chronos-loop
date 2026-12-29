"""KRN-05 二相冪等ランナー (Chronos-Loop R01-R03)。

状態遷移 (契約v2 EFFECT_TRANSITIONS を試行ごとに適用):
  intent -> dispatching -> confirmed / failed / unknown
  unknown -> confirmed / failed (照合のみ。再実行しない)
  failed  -> intent (新しい試行 attempts+1 としてのみ再試行)
  intent (protocol=2, 未送信確定) -> failed (照合で未適用確定時のみ)
  intent (protocol=1, 旧DB) は送信済みの可能性があるため照合で両方向可。

全遷移は (effect_key, attempts, status, version) の条件付きUPDATEで行い、
更新1件のときだけ同じトランザクションでイベントを1件追加する。遅れて返った
古い処理・競合した照合は結果・履歴・revision を書き換えない。
処理本体・照会関数はDB書込ロックの外で呼ぶ。

識別 (R03):
  入力版   = contracts.input_version.input_version (文字列は明示版としてそのまま)
  実行単位 = domain, task_id, step, input_version (spec_hash は別管理)
  操作     = scope, target, operation, occurrence_id
  旧API (操作情報なし) はローカル名前空間で実行単位から決定的に導出する。
  外部操作は gate_action から操作を導出するか、明示 operation_key を渡すこと。
"""
from __future__ import annotations

import json
import time

from agent_large.contracts.input_version import input_version as _contract_version
from agent_large.contracts.input_version import spec_hash as _contract_spec_hash
from agent_large.contracts.types import canonical, sha256_hex
from agent_large.kernel.ledger import KernelError, Ledger, Lease, LeaseRejected
from agent_large.safety.enforce import check_before_effect, peek_before_effect

_UNRESOLVED = ("intent", "dispatching", "unknown")


class UnknownOutcome(KernelError):
    """効果が適用されたか不明。effect_fn がこれを投げたら unknown になる。"""


class DefinitiveFailure(KernelError):
    """効果が適用されていないことが確定した失敗。再試行可能。"""


class _GateHold(Exception):
    """intent 確定直前の承認確定に失敗。トランザクションを戻して保留を返す。"""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


def compute_input_version(payload) -> str:
    """入力版。文字列は明示的な版としてそのまま、構造化入力は契約v2へ一本化。

    owner_id / retry_count 等の実行情報だけの変更では版が変わらない。
    """
    if isinstance(payload, str):
        return payload
    return _contract_version(payload)


def effect_key(task_id: str, input_version: str) -> str:
    """旧API互換キー (ローカル名前空間・domain/step なし)。"""
    return _operation_key("local", task_id, "run",
                          _occurrence("", task_id, "", input_version))


def _legacy_key(task_id, version) -> str:
    """旧方式 (task_id+input_version) のキー。旧DB行の照合・引継ぎ用。"""
    return sha256_hex(canonical({"task_id": task_id,
                                  "input_version": version}))


def _occurrence(domain, task_id, step, version) -> str:
    return sha256_hex(canonical({"domain": domain, "task_id": task_id,
                                  "step": step, "input_version": version}))


def _operation_key(scope, target, operation, occurrence_id) -> str:
    return sha256_hex(canonical({"scope": scope, "target": target,
                                  "operation": operation,
                                  "occurrence_id": occurrence_id}))


def _resolve_identity(task_id, version, *, domain="", step="", spec=None,
                      spec_hash="", operation_key=None, gate_action=None):
    """(key, identity dict) を返す。意図の衝突検出に使う項目も含める。"""
    domain, step = str(domain or ""), str(step or "")
    if spec is not None:
        spec_hash = _contract_spec_hash(spec)
    if operation_key is not None:
        if isinstance(operation_key, dict):
            parts = [operation_key.get(k) for k in
                     ("scope", "target", "operation", "occurrence_id")]
        elif isinstance(operation_key, (tuple, list)) and len(operation_key) == 4:
            parts = list(operation_key)
        else:
            raise ValueError(
                "operation_key は scope/target/operation/occurrence_id の"
                " dict か4要素tuple")
        if not all(isinstance(x, str) and x for x in parts):
            raise ValueError("operation_key の各要素は空でない文字列が必須")
        scope, target, operation, occurrence_id = parts
    elif gate_action is not None:
        # 外部操作: 宛先と操作名から操作を特定し、発生IDは実行単位から導出する
        # (同じ意図の再試行・復旧では同一、入力変更は新しい発生)。
        action = gate_action if isinstance(gate_action, dict) else {}
        scope = str(action.get("destination") or "external")
        target = str(action.get("target") or task_id)
        operation = str(action.get("action") or "external_effect")
        occurrence_id = _occurrence(domain, task_id, step, version)
    else:
        scope, target, operation = "local", task_id, step or "run"
        occurrence_id = _occurrence(domain, task_id, step, version)
    identity = {"domain": domain, "step": step, "spec_hash": str(spec_hash or ""),
                "scope": scope, "target": target, "operation": operation,
                "occurrence_id": occurrence_id}
    return _operation_key(scope, target, operation, occurrence_id), identity


class TwoPhaseRunner:
    def __init__(self, ledger: Ledger, clock=time.time):
        self.ledger = ledger
        self._clock = clock

    # -- 照会 ---------------------------------------------------------------
    def get_effect(self, task_id: str, input_version, **identity_kw) -> dict | None:
        version = compute_input_version(input_version)
        key, _ = _resolve_identity(task_id, version, **identity_kw)
        with self.ledger._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM effects WHERE effect_key IN (?,?) "
                "ORDER BY CASE WHEN effect_key=? THEN 0 ELSE 1 END LIMIT 1",
                (key, _legacy_key(task_id, version), key)).fetchone()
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
        d["attempt_no"] = d.get("attempts")
        return d

    def _fetch(self, conn, key):
        row = conn.execute("SELECT * FROM effects WHERE effect_key=?",
                           (key,)).fetchone()
        return self._row(row) if row else None

    # -- 共通遷移 (R01: CAS + イベントは更新1件のときだけ) -------------------
    def _transition(self, key, *, expected_status, attempt_no, version,
                    new_status, task_id, lease, event_type, payload,
                    result_json="__keep__", epoch=None):
        """条件付き遷移。成功したら更新後の行、競合 (0件) なら None。

        lease 指定時は世代・失効を検証し、失効した書き手は LeaseRejected
        (変更0・イベントなし)。
        """
        with self.ledger._write_txn() as conn:
            if lease is not None:
                self.ledger._validate_lease(conn, lease)
            if result_json == "__keep__":
                cur = conn.execute(
                    "UPDATE effects SET status=?, version=version+1, "
                    "epoch=?, updated_at=? WHERE effect_key=? AND attempts=? "
                    "AND status=? AND version=?",
                    (new_status,
                     lease.epoch if lease else (epoch or 0),
                     float(self._clock()), key, attempt_no,
                     expected_status, version))
            else:
                cur = conn.execute(
                    "UPDATE effects SET status=?, result=?, version=version+1, "
                    "epoch=?, updated_at=? WHERE effect_key=? AND attempts=? "
                    "AND status=? AND version=?",
                    (new_status, result_json,
                     lease.epoch if lease else (epoch or 0),
                     float(self._clock()), key, attempt_no,
                     expected_status, version))
            if cur.rowcount != 1:
                return None
            self.ledger._append_event(
                conn, "KRN-05", event_type, task_id,
                epoch=lease.epoch if lease else (epoch or 0), payload=payload)
            return self._fetch(conn, key)

    # -- 二相実行 -------------------------------------------------------------
    def run(self, task_id: str, input_version, effect_fn, *,
            lease: Lease | None = None, gate_action=None,
            external_effect: bool = False,
            approval_store=None, approval_token: str = "", gate_config=None,
            domain: str = "", step: str = "", spec=None, spec_hash: str = "",
            operation_key=None) -> dict:
        """効果を最大1回だけ実行する。

        返り値 status:
        - confirmed: 今回実行して確定
        - duplicate_confirmed: 同一操作で確定済み（effect_fn は呼ばない）
        - unknown: 成否不明。再実行せず照合する
        - needs_reconcile: intent/dispatching/unknown が残留。effect_fn は呼ばない
        DefinitiveFailure は未適用確定として伝播し、次回 run で新試行になる。
        失効リース・競合で書き込めない場合は LeaseRejected（変更0）。
        KeyboardInterrupt/SystemExit は変換せず、未確定状態を保って伝播する。

        外部効果(external_effect=True、または gate_action 指定)は実行直前に
        共通ゲートを通す。承認の消費は新規試行の intent 確定と同じ
        トランザクション内で1回だけ行う（重複・保留で消費しない）。
        """
        # 事前確認は承認を消費しない。重複・照合待ち・失効リースで
        # 未実行のまま新しい承認を失わないため、消費は新規試行の
        # intent 確定と同じ書込トランザクション内で1回だけ行う。
        allowed, gate_status, gate_result = peek_before_effect(
            gate_action, external_effect=external_effect, store=approval_store,
            token=approval_token, config=gate_config, now=float(self._clock()))
        if not allowed:
            return {"status": gate_status, "executed": False, "task_id": task_id,
                    "reason": gate_result.reason if gate_result else "gate_action required"}
        version = compute_input_version(input_version)
        key, identity = _resolve_identity(
            task_id, version, domain=domain, step=step, spec=spec,
            spec_hash=spec_hash, operation_key=operation_key,
            gate_action=gate_action)
        try:
            return self._phase1_and_run(
                task_id, version, key, identity, effect_fn, lease,
                gate_action, external_effect, approval_store, approval_token,
                gate_config)
        except _GateHold as hold:
            return {"status": hold.status, "executed": False,
                    "task_id": task_id, "reason": hold.reason}

    def _consume_gate(self, gate_action, external_effect, store, token, config):
        allowed, status, result = check_before_effect(
            gate_action, external_effect=external_effect, store=store,
            token=token, config=config, now=float(self._clock()), consume=True)
        if not allowed:
            raise _GateHold(status, result.reason if result
                            else "gate_action required")

    @staticmethod
    def _check_identity(row, task_id, version, identity):
        """同じ操作キーで意図 (タスク・入力版・実行単位) が違えば衝突として保留。"""
        if row["task_id"] != task_id or row["input_version"] != version:
            raise KernelError(
                "operation_key 衝突: 同じ操作キーでタスク/入力版が異なるため保留")
        for field in ("domain", "step"):
            if (row.get(field) or "") and identity[field] and \
                    row[field] != identity[field]:
                raise KernelError(
                    f"operation_key 衝突: {field} が異なるため保留")

    def _phase1_and_run(self, task_id, version, key, identity, effect_fn, lease,
                        gate_action, external_effect, approval_store,
                        approval_token, gate_config):
        now = float(self._clock())
        # Phase 1: intent を先行コミット（実行前に意図を残す）
        with self.ledger._write_txn() as conn:
            if lease is not None:
                self.ledger._validate_lease(conn, lease)
            row = conn.execute(
                "SELECT * FROM effects WHERE effect_key IN (?,?) "
                "ORDER BY CASE WHEN effect_key=? THEN 0 ELSE 1 END LIMIT 1",
                (key, _legacy_key(task_id, version), key)).fetchone()
            if row is not None:
                current = self._row(row)
                key = current["effect_key"]  # 旧DB行は旧キーのまま引き継ぐ
                self._check_identity(current, task_id, version, identity)
                status = current["status"]
                if status == "confirmed":
                    return current | {"status": "duplicate_confirmed",
                                      "effect_status": status, "executed": False}
                if status in _UNRESOLVED:
                    return current | {"status": "needs_reconcile",
                                      "effect_status": status, "executed": False}
                if status != "failed":
                    raise KernelError(f"未知の effect 状態のため保留: {status}")
                # failed（未適用が確定）だけ、新しい試行として再試行を許可する
                self._consume_gate(gate_action, external_effect,
                                   approval_store, approval_token, gate_config)
                cur = conn.execute(
                    "UPDATE effects SET status='intent', result=NULL, "
                    "attempts=attempts+1, version=version+1, epoch=?, "
                    "domain=?, step=?, spec_hash=?, protocol=2, updated_at=? "
                    "WHERE effect_key=? AND attempts=? AND status='failed' "
                    "AND version=?",
                    (lease.epoch if lease else 0, identity["domain"],
                     identity["step"], identity["spec_hash"], now, key,
                     current["attempts"], current["version"]))
                if cur.rowcount != 1:
                    raise LeaseRejected("再試行の競合により変更0で保留する")
                attempt_no = current["attempts"] + 1
                row_version = current["version"] + 1
            else:
                self._consume_gate(gate_action, external_effect,
                                   approval_store, approval_token, gate_config)
                conn.execute(
                    "INSERT INTO effects(effect_key,task_id,input_version,status,"
                    "result,attempts,epoch,created_at,updated_at,version,domain,"
                    "step,spec_hash,scope,target,operation,occurrence_id,protocol)"
                    " VALUES(?,?,?,'intent',NULL,1,?,?,?,?,?,?,?,?,?,?,?,2)",
                    (key, task_id, version, lease.epoch if lease else 0,
                     now, now, 0, identity["domain"], identity["step"],
                     identity["spec_hash"], identity["scope"],
                     identity["target"], identity["operation"],
                     identity["occurrence_id"]))
                attempt_no, row_version = 1, 0
            self.ledger._append_event(
                conn, "KRN-05", "effect_intent", task_id,
                epoch=lease.epoch if lease else 0,
                payload={"effect_key": key, "input_version": version,
                         "attempt_no": attempt_no, **identity})

        # Phase 1b: dispatching を確定してから処理を呼ぶ (R02)。
        # ここで競合・失効したら effect_fn は呼ばない。
        dispatched = self._transition(
            key, expected_status="intent", attempt_no=attempt_no,
            version=row_version, new_status="dispatching", task_id=task_id,
            lease=lease, event_type="effect_dispatching",
            payload={"effect_key": key, "input_version": version,
                     "attempt_no": attempt_no})
        if dispatched is None:
            raise LeaseRejected("dispatching 確定の競合により実行しない")
        row_version = dispatched["version"]
        epoch = lease.epoch if lease else 0

        def settle(new_status, event_type, detail, result_json="__keep__"):
            return self._transition(
                key, expected_status="dispatching", attempt_no=attempt_no,
                version=row_version, new_status=new_status, task_id=task_id,
                lease=lease, event_type=event_type, epoch=epoch,
                payload={"effect_key": key, "input_version": version,
                         "attempt_no": attempt_no, **detail},
                result_json=result_json)

        # Phase 2: 実行（トランザクション外。外部効果はここで起きる）
        try:
            result = effect_fn()
        except DefinitiveFailure:
            settled = settle("failed", "effect_failed",
                             {"error": "definitive_failure"}, result_json=None)
            if settled is None:
                # 既に照合等で確定済み。未適用確定として再試行させない。
                raise LeaseRejected(
                    "確定済みの結果があるため DefinitiveFailure を適用しない")
            raise
        except (KeyboardInterrupt, SystemExit):
            # 停止要求は通常結果に変換しない。未確定 (unknown) を保って伝播。
            try:
                settle("unknown", "effect_unknown",
                       {"error": "interrupted"}, result_json=None)
            except LeaseRejected:
                pass  # 失効書き手は変更0。元の停止要求を優先する
            raise
        except BaseException as exc:  # 成否不明: 再実行せず unknown に倒す
            settled = settle("unknown", "effect_unknown",
                             {"error": type(exc).__name__}, result_json=None)
            if settled is None:
                current = self.get_effect(task_id, version,
                                          domain=identity["domain"],
                                          step=identity["step"],
                                          operation_key=(
                                              identity["scope"], identity["target"],
                                              identity["operation"],
                                              identity["occurrence_id"]))
                return current | {"executed": True}
            return settled | {"executed": True}
        try:
            result_json = json.dumps(result, ensure_ascii=False, sort_keys=True,
                                     allow_nan=False)
        except (TypeError, ValueError):
            settled = settle("unknown", "effect_unknown",
                             {"error": "result_not_jsonable"}, result_json=None)
            if settled is None:
                raise LeaseRejected("確定済みの結果があるため上書きしない")
            return settled | {"executed": True}

        # Phase 3: confirm（世代・試行・版を再検証。旧世代なら変更0で拒否）
        settled = settle("confirmed", "effect_confirmed", {},
                         result_json=result_json)
        if settled is None:
            current = self.get_effect(task_id, version,
                                      domain=identity["domain"],
                                      step=identity["step"],
                                      operation_key=(
                                          identity["scope"], identity["target"],
                                          identity["operation"],
                                          identity["occurrence_id"]))
            return current | {"executed": True}
        return settled | {"executed": True}

    # -- 照合 ---------------------------------------------------------------
    def reconcile(self, task_id: str, input_version, check_fn, *,
                  lease: Lease | None = None, domain: str = "", step: str = "",
                  spec=None, spec_hash: str = "", operation_key=None,
                  gate_action=None) -> dict:
        """成否不明の効果を外部状態と照合する（再実行はしない）。

        check_fn() の三値:
          True / (True, result) : 適用済み -> confirmed
          False / (False, None) : 今後も適用されないことが確定 -> failed
          None / (None, None)   : 不明 -> 状態を変えず reconciled=False
        それ以外 (文字列・数値・空list等) は TypeError で、未適用確定にしない。
        照会例外は伝播し、状態は変えない。

        dispatching (実行中) は照会結果で失敗にしない。回復担当が新しい
        リース (より新しい epoch) を持つ場合だけ引き継いで照合できる。
        競合した照合 (更新0件) は reconciled=False で最新行を返し、
        イベント・revision を増やさない。
        """
        version = compute_input_version(input_version)
        key, identity = _resolve_identity(
            task_id, version, domain=domain, step=step, spec=spec,
            spec_hash=spec_hash, operation_key=operation_key,
            gate_action=gate_action)
        with self.ledger._read_conn() as conn:
            current = self._fetch(conn, key) or self._fetch(
                conn, _legacy_key(task_id, version))
        if current is None:
            raise KernelError(f"照合対象の効果がない: {task_id} {version}")
        self._check_identity(current, task_id, version, identity)
        status = current["status"]
        if status in ("confirmed", "failed"):
            return current | {"reconciled": False}
        if status == "dispatching" and not (
                lease is not None and lease.epoch > (current.get("epoch") or 0)):
            # 実行中: 「まだ届いていない」を「適用されない」と混同しない
            return current | {"reconciled": False}
        if status not in _UNRESOLVED:
            raise KernelError(f"未知の effect 状態のため保留: {status}")

        outcome = check_fn()  # 書込ロックの外で照会する
        applied, result = self._parse_check(outcome)
        if applied is None:
            return current | {"reconciled": False}
        if status == "intent" and (current.get("protocol") or 1) >= 2 and applied:
            raise KernelError(
                "dispatching 前の intent に対して適用済みと矛盾するため保留する")
        new_status = "confirmed" if applied else "failed"
        try:
            result_json = (json.dumps(result, ensure_ascii=False, sort_keys=True,
                                      allow_nan=False)
                           if applied and result is not None else None)
        except (TypeError, ValueError) as exc:
            raise TypeError(f"照合結果がJSON化できない: {exc}") from exc
        settled = self._transition(
            current["effect_key"], expected_status=status,
            attempt_no=current["attempts"],
            version=current["version"], new_status=new_status,
            task_id=task_id, lease=lease, event_type="effect_reconciled",
            epoch=current.get("epoch") or 0,
            payload={"effect_key": key, "input_version": version,
                     "attempt_no": current["attempts"], "applied": applied,
                     "status": new_status},
            result_json=result_json)
        if settled is None:
            with self.ledger._read_conn() as conn:
                latest = self._fetch(conn, current["effect_key"])
            return latest | {"reconciled": False}
        return settled | {"reconciled": True}

    @staticmethod
    def _parse_check(outcome):
        if outcome is None:
            return None, None
        if type(outcome) is bool:
            return outcome, None
        if isinstance(outcome, tuple) and len(outcome) == 2:
            applied, result = outcome
            if applied is None:
                return None, None
            if type(applied) is bool:
                return applied, result
        raise TypeError(
            "check_fn は True/False/None か (bool|None, result) を返すこと: "
            f"{outcome!r}")
