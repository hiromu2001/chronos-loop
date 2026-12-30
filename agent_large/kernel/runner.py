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
import sqlite3
import time

from agent_large.contracts.input_version import input_version as _contract_version
from agent_large.contracts.input_version import spec_hash as _contract_spec_hash
from agent_large.contracts.types import canonical, sha256_hex
from agent_large.kernel.ledger import KernelError, Ledger, Lease, LeaseRejected
from agent_large.safety import exthold


def _require_trusted_local_fn(fn, depth: int = 3) -> None:
    # execgate は airoute 側の信頼登録簿 (mark_local と共通)。循環を避けて遅延 import。
    from agent_large.airoute.execgate import require_trusted_local_fn
    require_trusted_local_fn(fn, depth=depth + 1)
from agent_large.safety.enforce import check_before_effect, peek_before_effect

_UNRESOLVED = ("intent", "dispatching", "unknown")
DEFAULT_MAX_ATTEMPTS = 5
_NOT_APPLIED_KINDS = ("original_terminated", "external_final_response",
                      "local_artifact_absent")


class UnknownOutcome(KernelError):
    """効果が適用されたか不明。effect_fn がこれを投げたら unknown になる。"""


class DefinitiveFailure(KernelError):
    """効果が適用されていないことが確定した失敗。再試行可能。"""


class NotApplied:
    """未適用の確定証明 (P0-01)。bare False では dispatching/unknown を failed にしない。

    kind:
      original_terminated     元処理が終了したことを呼出側が確認した
      external_final_response 外部サービスが未適用を確定応答で返した
      local_artifact_absent   ローカル実験の成果物不在 (scope=local の操作だけ)
    単なる検索結果なし・期限切れ・成果物不在は証明にならず unknown のまま。
    """

    def __init__(self, kind: str, ref: str = "", *,
                 effect_key: str | None = None,
                 attempt_no: int | None = None,
                 lease_resource: str | None = None,
                 origin_epoch: int | None = None):
        if kind not in _NOT_APPLIED_KINDS:
            raise ValueError(f"未適用の証明種別が不正: {kind!r}")
        ref_text = str(ref or "").strip()
        if not ref_text:
            raise ValueError("未適用の証明には空でない証拠参照 (ref) が必須")
        self.kind = kind
        self.ref = ref_text[:200]
        # 対象操作の束縛 (P0-01)。指定時は照合時に対象行と一致を要求する。
        self.effect_key = str(effect_key) if effect_key is not None else None
        self.attempt_no = int(attempt_no) if attempt_no is not None else None
        self.lease_resource = (str(lease_resource)
                               if lease_resource is not None else None)
        self.origin_epoch = (int(origin_epoch)
                             if origin_epoch is not None else None)

    def digest(self) -> str:
        parts = [self.kind, self.ref, self.effect_key or "",
                 "" if self.attempt_no is None else str(self.attempt_no),
                 self.lease_resource or "",
                 "" if self.origin_epoch is None else str(self.origin_epoch)]
        return sha256_hex(":".join(parts).encode("utf-8"))

    @classmethod
    def for_effect(cls, kind: str, ref: str, row: dict) -> "NotApplied":
        """照合対象の効果行 (get_effect の返り値) に束縛した証明を作る。"""
        return cls(kind, ref, effect_key=row.get("effect_key"),
                   attempt_no=row.get("attempts"),
                   lease_resource=row.get("lease_resource") or "",
                   origin_epoch=row.get("epoch") or 0)

    def is_bound(self) -> bool:
        """操作・試行・元世代がすべて固定されているか (P0-02/P0-01)。

        資源 (lease_resource) は dispatching 前に確定した行では空文字を許す
        が、None (未指定) は許さない。"""
        return (bool(self.ref) and bool(self.effect_key)
                and self.attempt_no is not None
                and self.lease_resource is not None
                and self.origin_epoch is not None)

    def matches(self, row: dict) -> bool:
        """この証明が照合対象の操作・試行・資源・世代と完全一致するか。
        束縛が1つでも欠けた証明は一致しない (自己申告の証明を通さない)。"""
        if not self.is_bound():
            return False
        return (self.effect_key == row.get("effect_key")
                and self.attempt_no == row.get("attempts")
                and self.lease_resource == (row.get("lease_resource") or "")
                and self.origin_epoch == (row.get("epoch") or 0))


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


def _operation_scope(operation_key) -> str:
    if isinstance(operation_key, dict):
        return str(operation_key.get("scope") or "")
    if isinstance(operation_key, (tuple, list)) and operation_key:
        return str(operation_key[0] or "")
    return ""


class TwoPhaseRunner:
    def __init__(self, ledger: Ledger, clock=time.time, *, killswitch=None,
                 max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                 proof_verifiers: dict | None = None,
                 local_builtin_steps=None, local_builtin_callables=None,
                 require_stop_target: bool | None = None):
        self.ledger = ledger
        self._clock = clock
        # 未適用証明の実体検証器 (P0-01)。kind -> fn(proof, effect_row) -> True。
        # original_terminated / external_final_response は検証器が無ければ
        # 未適用にしない (unknown 維持)。リース世代だけでは外部処理の終了を
        # 証明できないため (旧処理は応答待ちのまま生きている可能性がある)。
        self.proof_verifiers = dict(proof_verifiers or {})
        # 外部効果を持ち得ない信頼済み組み込み処理 (PRE-C01)。
        # local_only=True は工程名だけの登録 (タプル形式) では受理しない。
        # dict {工程名: 実行関数} で実関数を登録し、実行関数が登録された
        # callable と同一オブジェクトである場合だけ許可する。
        if isinstance(local_builtin_steps, dict):
            self.local_builtin_steps = frozenset(
                str(k) for k in local_builtin_steps)
            callables = dict(local_builtin_steps)
        else:
            self.local_builtin_steps = frozenset(
                str(x) for x in (local_builtin_steps or ()))
            callables = {}
        if local_builtin_callables:
            callables.update(local_builtin_callables)
        self.local_builtin_callables = {str(k): v for k, v in callables.items()}
        for _name, _fn in self.local_builtin_callables.items():
            if not callable(_fn):
                raise ValueError(
                    f"local_builtin の登録は callable が必須: {_name!r}")
            # 自己宣言だけでは信頼済み組み込みにならない (Astra第6回前監査 P0-1):
            # 信頼済みの呼出元が、信頼済みモジュールで定義した関数だけ登録できる。
            _require_trusted_local_fn(_fn, depth=3)
        # 停止制御 (P0-08)。指定時は新規試行の確定前・dispatching 直前・
        # 実処理の呼出直前に確認し、不明・破損も停止として扱う。
        self.killswitch = killswitch
        # 停止対象 (分野) を解決できない実行は、停止装置があるとき既定で保留する
        # (Router・ExecGate・工程ワークフローと同じ。Astra第6回前監査 P0-4)。
        self.require_stop_target = (killswitch is not None
                                    if require_stop_target is None
                                    else bool(require_stop_target))
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts は1以上の整数")
        self.max_attempts = max_attempts

    def register_local_builtin(self, step: str, fn) -> None:
        """信頼済みローカル組み込み処理の実関数を登録する (PRE-C01)。

        呼出側が実際に実行する関数オブジェクトそのものを登録し、
        local_only 実行・未適用照合の双方で同一性を必須にする。"""
        if not callable(fn):
            raise ValueError("local_builtin の登録は callable が必須")
        _require_trusted_local_fn(fn, depth=3)
        if step is not None and type(step) is not str:
            # str 継承クラスの __hash__ / __str__ などホスト定義コードを呼ばない
            raise TypeError("step は素の str だけ")
        name = step or "run"
        self.local_builtin_steps = frozenset(
            set(self.local_builtin_steps) | {name})
        self.local_builtin_callables[name] = fn

    def _stopped(self, domain: str = "", skill: str = "") -> str:
        """停止理由 (空文字なら実行可)。全体・全自動・分野・スキルを確認 (P0-08)。"""
        if self.killswitch is None:
            return ""
        try:
            ok, reason = self.killswitch.check_automatic(
                domain or "", skill or "",
                require_target=self.require_stop_target)
        except Exception:
            return "停止状態を読めないため保留"
        return "" if ok else (reason or "停止中")

    def _stop_check(self, task_id: str, domain: str = "",
                    skill: str = "") -> str:
        """呼出側の指定に加え、台帳のタスクが持つ分野・スキルも必ず確認する。

        停止対象は呼出側の自己申告だけに頼らない (Astra第6回前監査 P0-4)。
        呼出側が分野を省略・別名にしても、台帳に登録済みタスクの分野停止を
        素通りさせない。"""
        if self.killswitch is None:
            return ""
        t_domain = t_skill = ""
        try:
            task = self.ledger.find_task(task_id) if task_id else None
        except Exception:
            return "停止対象を台帳から解決できないため保留"
        if task is not None:
            payload = task.get("payload") or {}
            t_skill = str(payload.get("skill") or "") \
                if isinstance(payload, dict) else ""
            t_domain = str(task.get("domain") or "")
        main = (domain or t_domain, skill or t_skill)
        targets = [main]
        if (t_domain, t_skill) != main and (t_domain or t_skill):
            targets.append((t_domain, t_skill))
        for d, sk in targets:
            reason = self._stopped(d, sk)
            if reason:
                return reason
        return ""

    # -- 照会 ---------------------------------------------------------------
    def get_effect(self, task_id: str, input_version, **identity_kw) -> dict | None:
        version = compute_input_version(input_version)
        key, _ = _resolve_identity(task_id, version, **identity_kw)
        with self.ledger._read_conn() as conn:
            row = self._find_row(conn, task_id, version, key)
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

    @staticmethod
    def _log_history(conn, key, attempt_no, status, epoch, resource, detail,
                     now):
        """試行履歴の追記 (P0-01)。更新・削除は台帳のトリガーが拒否する。"""
        conn.execute(
            "INSERT INTO effect_history(effect_key,attempt_no,status,epoch,"
            "lease_resource,detail,created_at) VALUES(?,?,?,?,?,?,?)",
            (key, int(attempt_no), status, int(epoch or 0), resource or "",
             str(detail or "")[:200], float(now)))

    def attempt_history(self, task_id: str, input_version, **identity_kw) -> list:
        """この操作の試行履歴 (追記のみ)。"""
        version = compute_input_version(input_version)
        key, _ = _resolve_identity(task_id, version, **identity_kw)
        with self.ledger._read_conn() as conn:
            row = self._find_row(conn, task_id, version, key)
            use = row["effect_key"] if row is not None else key
            rows = conn.execute(
                "SELECT * FROM effect_history WHERE effect_key=? ORDER BY id",
                (use,)).fetchall()
        return [dict(r) for r in rows]

    def _find_row(self, conn, task_id, version, key):
        """操作の既存行を探す。旧台帳の旧版キーも対応表で解決する (P0-07)。

        対応不能・多対一・保留中の旧版が同じタスクにある場合は KernelError
        で保留する (新規操作として再実行しない)。
        """
        row = conn.execute("SELECT * FROM effects WHERE effect_key=?",
                           (key,)).fetchone()
        if row is not None:
            return row
        candidates = {}
        legacy_hashes = {version}
        has_map_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='legacy_version_map'").fetchone() is not None
        held = set()
        if has_map_table:
            try:
                for r in conn.execute(
                        "SELECT legacy_hash FROM legacy_version_map "
                        "WHERE input_version=? AND status='mapped'", (version,)):
                    legacy_hashes.add(r[0])
                held = {r[0] for r in conn.execute(
                    "SELECT legacy_hash FROM legacy_version_map "
                    "WHERE status!='mapped'")}
            except sqlite3.Error as exc:
                # 対応表の読取不能は「保留なし」にせず保留する (P0-07)。
                raise KernelError(
                    "旧版対応表を読めないため、新規操作として実行せず保留する"
                ) from exc
        for lh in legacy_hashes:
            r = conn.execute("SELECT * FROM effects WHERE effect_key=?",
                             (_legacy_key(task_id, lh),)).fetchone()
            if r is not None:
                candidates[r["effect_key"]] = r
        if len(candidates) > 1:
            raise KernelError(
                "旧台帳の対応が多対一のため保留: 同じ入力版に複数の旧操作がある")
        if candidates:
            return next(iter(candidates.values()))
        # 対応表の欠落・未対応・復元不能な旧操作 (protocol=1) を新規扱いしない。
        # 旧キーを継承した行は、再試行で protocol が 2 に上がった後も対象にする
        # (プロトコル番号に依存せず、キーの形で旧行を識別する。P0-07)。
        legacy_rows = [
            r for r in conn.execute(
                "SELECT effect_key,input_version,protocol FROM effects "
                "WHERE task_id=?", (task_id,)).fetchall()
            if (r["protocol"] or 1) == 1
            or r["effect_key"] == _legacy_key(task_id, r["input_version"])]
        for r in legacy_rows:
            if r["input_version"] in held or r["input_version"] not in legacy_hashes:
                raise KernelError(
                    "旧版との対応が未解決・復元不能なタスクのため、"
                    "新規操作として実行せず保留する")
        return None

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
            self._log_history(
                conn, key, attempt_no, new_status,
                lease.epoch if lease else (epoch or 0),
                lease.resource_id if lease else "", event_type,
                float(self._clock()))
            if lease is not None and new_status == "dispatching":
                conn.execute(
                    "UPDATE effects SET lease_resource=? WHERE effect_key=?",
                    (lease.resource_id, key))
            return self._fetch(conn, key)

    # -- 二相実行 -------------------------------------------------------------
    def run(self, task_id: str, input_version, effect_fn, *,
            lease: Lease | None = None, gate_action=None,
            external_effect: bool = False,
            approval_store=None, approval_token: str = "", gate_config=None,
            domain: str = "", step: str = "", spec=None, spec_hash: str = "",
            operation_key=None, stop_domain: str = "", skill: str = "",
            local_only: bool = False, pin: dict | None = None) -> dict:
        """効果を最大1回だけ実行する。

        pin={run_id,input_version,spec_hash,required} を渡すと、新しい試行の
        intent 確定と同じトランザクションで完了時の証拠仕様を固定する
        (実行開始と固定が別々にならない。P0-06)。試行番号は効果の試行数。

        local_only=True は外部効果を持ち得ないローカル処理であることを呼出側が
        保証する宣言。local_artifact_absent の未適用証明はこの行だけに使える
        (P0-01)。外部操作 (gate_action / external_effect) とは併用できない。

        stop_domain は停止確認だけに使う分野名 (操作IDには含めない)。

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
        if getattr(self.ledger, "restore_unreconciled", False) \
                or getattr(self.ledger, "is_retired", lambda: False)():
            # (退役済みの元台帳は、開いたままのオブジェクトでも DB の退役印を
            # 読み直して同様に止める。OPUS6-C2)
            # 別パスへ復元した台帳は、元の台帳と照合するまで新規実行しない
            # (既存の確定済み・未確定の操作の照会は duplicate/needs_reconcile で返す)。
            with self.ledger._read_conn() as conn:
                version0 = compute_input_version(input_version)
                key0, _ = _resolve_identity(
                    task_id, version0, domain=domain, step=step, spec=spec,
                    spec_hash=spec_hash, operation_key=operation_key,
                    gate_action=gate_action)
                existing = self._find_row(conn, task_id, version0, key0)
            if existing is None or existing["status"] == "failed":
                return {"status": "restore_unreconciled", "executed": False,
                        "task_id": task_id,
                        "reason": "復元先の台帳は元の台帳と未照合のため実行しない"}
        if local_only and (gate_action is not None or external_effect):
            raise ValueError("local_only は外部操作と併用できない")
        if local_only and operation_key is not None \
                and _operation_scope(operation_key) not in ("local", ""):
            # 外部操作を示す operation_key との併用は、保留・承認を迂回する抜け道
            # になる (Astra第6回前監査 P0-1)。
            raise ValueError("local_only は外部操作の operation_key と併用できない")
        # 公開版は外部実行をコード上で保留する (Astra第5回 C-1)。外部効果を
        # 持ち得ない登録済み組み込み処理 (local_only) 以外は、外部操作の指定の
        # 有無・operation_key の値にかかわらず、関数を0回しか呼ばず台帳も書かない。
        if exthold.external_held() and not local_only:
            return {"status": exthold.HOLD_REASON, "executed": False,
                    "task_id": task_id,
                    "reason": "公開版は外部実行をコード上で保留している"}
        # 外部操作を示す operation_key (scope が local 以外) は、外部効果の宣言
        # (gate_action / external_effect) なしでは承認なしで関数へ進めない。
        if operation_key is not None and not local_only \
                and gate_action is None and not external_effect \
                and _operation_scope(operation_key) not in ("local", ""):
            return {"status": "gate_required", "executed": False,
                    "task_id": task_id,
                    "reason": "外部操作を示す operation_key は承認 (gate_action) が必須"}
        if pin is not None:
            # 形式を先に検証する (不正なら実行を始めない)。
            self.ledger._normalize_pin(
                pin.get("run_id"), 1, pin.get("input_version"),
                pin.get("spec_hash"), pin.get("required"))
            self.ledger.get_task(task_id)
        # 事前確認は承認を消費しない。重複・照合待ち・失効リースで
        # 未実行のまま新しい承認を失わないため、消費は新規試行の
        # intent 確定と同じ書込トランザクション内で1回だけ行う。
        allowed, gate_status, gate_result = peek_before_effect(
            gate_action, external_effect=external_effect, store=approval_store,
            token=approval_token, config=gate_config, now=float(self._clock()))
        if not allowed:
            return {"status": gate_status, "executed": False, "task_id": task_id,
                    "reason": gate_result.reason if gate_result else "gate_action required"}
        if (gate_action is not None or external_effect) \
                and operation_key is None:
            # 外部操作は業務上の操作IDを明示する (P0-07)。入力ハッシュから
            # 導出した操作IDは旧版・移行後の再実行につながり得るため使わない。
            return {"status": "operation_id_required", "executed": False,
                    "task_id": task_id,
                    "reason": "外部操作には明示的な operation_key が必要"}
        # 外部操作は元資源 (リース) と操作仕様を必須にする。空のままだと再試行時の
        # 元資源・仕様の照合を省略できてしまう (Astra第5回 C-1)。
        if (gate_action is not None or external_effect) and not local_only:
            if lease is None:
                return {"status": "external_resource_required",
                        "executed": False, "task_id": task_id,
                        "reason": "外部操作には元資源のリースが必須"}
            if spec is None and not spec_hash:
                return {"status": "external_spec_required",
                        "executed": False, "task_id": task_id,
                        "reason": "外部操作には操作仕様 (spec/spec_hash) が必須"}
        if local_only:
            step_name = str(step or "") or "run"
            if step_name not in self.local_builtin_steps:
                # 呼出側の自己宣言だけで外部効果なしとは扱わない (P0-01)。
                raise ValueError(
                    "local_only は信頼済み組み込み処理 (local_builtin_steps) の"
                    "工程だけに使える")
            registered_fn = self.local_builtin_callables.get(step_name)
            if registered_fn is None or effect_fn is not registered_fn:
                # 工程名だけの登録では任意関数を local_only 実行できない。
                raise ValueError(
                    "local_only は登録済み組み込み関数と同一の実行関数だけに使える")
        stop_domain = stop_domain or domain
        stop_reason = self._stop_check(task_id, stop_domain, skill)
        if stop_reason:
            return {"status": "stopped", "executed": False,
                    "task_id": task_id, "reason": stop_reason}
        version = compute_input_version(input_version)
        key, identity = _resolve_identity(
            task_id, version, domain=domain, step=step, spec=spec,
            spec_hash=spec_hash, operation_key=operation_key,
            gate_action=gate_action)
        if pin is not None:
            # 登録する pin は、実際に実行する操作の仕様・入力版と一致すること
            # (辞書等から算出した入力版も含めて常に照合する。P0-06)。
            if pin.get("input_version") != version:
                raise ValueError("pin の input_version が実行する入力版と異なる")
            if identity["spec_hash"] \
                    and pin.get("spec_hash") != identity["spec_hash"]:
                raise ValueError("pin の spec_hash が実行する操作仕様と異なる")
        try:
            return self._phase1_and_run(
                task_id, version, key, identity, effect_fn, lease,
                gate_action, external_effect, approval_store, approval_token,
                gate_config, stop_domain, local_only, pin, skill=skill)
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
        # 旧キーの行は、再試行で protocol が上がった後も旧キーのまま残る。
        # キーが「このタスクと保存済みの旧版」から作った旧キーと一致する行だけを、
        # 対応表で解決済みの旧操作として扱う (再起動後も衝突扱いにしない)。
        legacy = row["task_id"] == task_id \
            and row["effect_key"] == _legacy_key(task_id, row["input_version"])
        if row["task_id"] != task_id or (
                row["input_version"] != version and not legacy):
            # 旧版キーの行は _find_row が対応表で解決済みのものだけ通る
            raise KernelError(
                "operation_key 衝突: 同じ操作キーでタスク/入力版が異なるため保留")
        for field in ("domain", "step"):
            if (row.get(field) or "") and identity[field] and \
                    row[field] != identity[field]:
                raise KernelError(
                    f"operation_key 衝突: {field} が異なるため保留")

    @staticmethod
    def _origin_execution_epoch(conn, current: dict) -> int:
        """直前の実行試行 (dispatching / intent) で使われた元の実行世代。

        照合 (reconcile) で effects.epoch が新世代リースに更新されていても、
        照合に使った有効な新世代リースの再利用は許容し、元の実行世代と
        同じ・古い世代での再試行だけを拒否する (P0-01)。"""
        if conn is not None:
            row = conn.execute(
                "SELECT epoch FROM effect_history WHERE effect_key=? "
                "AND status IN ('dispatching','intent') "
                "ORDER BY id DESC LIMIT 1",
                (current["effect_key"],)).fetchone()
            if row is not None and row[0] is not None:
                return int(row[0])
        return int(current.get("epoch") or 0)

    @classmethod
    def _check_retry(cls, current, lease, identity, locality, conn=None):
        """failed からの再試行条件 (P0-01)。元の資源・有効な新世代・同一操作仕様。

        リースの省略や別資源のリースで、資源に束縛された操作を再試行させない。
        元の実行世代と同じ・古い世代のリースでは再試行させない。"""
        bound = current.get("lease_resource") or ""
        if bound:
            if lease is None or lease.resource_id != bound:
                raise KernelError(
                    "再試行には元の操作と同じ資源の有効なリースが必要なため保留")
            origin_epoch = cls._origin_execution_epoch(conn, current)
            if int(lease.epoch) <= origin_epoch:
                raise KernelError(
                    "再試行のリース世代が元の実行世代より新しくないため保留")
        old_spec = current.get("spec_hash") or ""
        if old_spec and old_spec != (identity.get("spec_hash") or ""):
            raise KernelError(
                "再試行の操作仕様 (spec_hash) が元の操作と異なるため保留")
        if (current.get("locality") or "") != locality:
            raise KernelError(
                "再試行のローカル宣言が元の操作と異なるため保留")

    def _phase1_and_run(self, task_id, version, key, identity, effect_fn, lease,
                        gate_action, external_effect, approval_store,
                        approval_token, gate_config, stop_domain="",
                        local_only=False, pin=None, skill=""):
        now = float(self._clock())
        locality = "local_only" if local_only else ""
        # Phase 1: intent を先行コミット（実行前に意図を残す）
        with self.ledger._write_txn() as conn:
            if lease is not None:
                self.ledger._validate_lease(conn, lease)
            row = self._find_row(conn, task_id, version, key)
            if (row is None or row["status"] == "failed") \
                    and self.ledger._retired_in_conn(conn):
                # 実行直前 (intent 確定と同じトランザクション内) に退役印を読み直す
                return {"status": "restore_unreconciled", "executed": False,
                        "task_id": task_id,
                        "reason": "元の台帳は復元先との照合で退役済みのため実行しない"}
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
                if int(current["attempts"]) >= self.max_attempts:
                    return current | {"status": "attempts_exhausted",
                                      "effect_status": status,
                                      "executed": False}
                # failed（未適用が確定）だけ、新しい試行として再試行を許可する
                # 承認の消費は停止確認を通過した実行直前に1回だけ行う (P0-02)。
                self._check_retry(current, lease, identity, locality, conn=conn)
                cur = conn.execute(
                    "UPDATE effects SET status='intent', result=NULL, "
                    "attempts=attempts+1, version=version+1, epoch=?, "
                    "domain=?, step=?, spec_hash=?, protocol=2, locality=?, "
                    "updated_at=? "
                    "WHERE effect_key=? AND attempts=? AND status='failed' "
                    "AND version=?",
                    (lease.epoch if lease else 0, identity["domain"],
                     identity["step"], identity["spec_hash"], locality, now, key,
                     current["attempts"], current["version"]))
                if cur.rowcount != 1:
                    raise LeaseRejected("再試行の競合により変更0で保留する")
                attempt_no = current["attempts"] + 1
                row_version = current["version"] + 1
                self._log_history(conn, key, attempt_no, "intent",
                                  lease.epoch if lease else 0,
                                  lease.resource_id if lease else "",
                                  "retry_intent", now)
            else:
                conn.execute(
                    "INSERT INTO effects(effect_key,task_id,input_version,status,"
                    "result,attempts,epoch,created_at,updated_at,version,domain,"
                    "step,spec_hash,scope,target,operation,occurrence_id,protocol,"
                    "locality)"
                    " VALUES(?,?,?,'intent',NULL,1,?,?,?,?,?,?,?,?,?,?,?,2,?)",
                    (key, task_id, version, lease.epoch if lease else 0,
                     now, now, 0, identity["domain"], identity["step"],
                     identity["spec_hash"], identity["scope"],
                     identity["target"], identity["operation"],
                     identity["occurrence_id"], locality))
                attempt_no, row_version = 1, 0
                self._log_history(conn, key, 1, "intent",
                                  lease.epoch if lease else 0,
                                  lease.resource_id if lease else "",
                                  "intent", now)
            if pin is not None:
                norm, body = self.ledger._normalize_pin(
                    pin["run_id"], attempt_no, pin["input_version"],
                    pin["spec_hash"], pin["required"])
                self.ledger._pin_in_txn(
                    conn, task_id, pin["run_id"], attempt_no,
                    pin["input_version"], pin["spec_hash"], norm, body,
                    effect_key=key)
            self.ledger._append_event(
                conn, "KRN-05", "effect_intent", task_id,
                epoch=lease.epoch if lease else 0,
                payload={"effect_key": key, "input_version": version,
                         "attempt_no": attempt_no, **identity})

        # 停止確認 (P0-08): intent 確定後・dispatching 確定前。dispatching 前の
        # intent (protocol=2) は未送信が確定なので failed にして保留を返す。
        stop_reason = self._stop_check(task_id, stop_domain or identity["domain"], skill)
        if stop_reason:
            self._transition(
                key, expected_status="intent", attempt_no=attempt_no,
                version=row_version, new_status="failed", task_id=task_id,
                lease=lease, event_type="effect_failed",
                payload={"effect_key": key, "attempt_no": attempt_no,
                         "error": "stopped_before_dispatch"},
                result_json=None)
            return {"status": "stopped", "executed": False,
                    "task_id": task_id, "reason": stop_reason}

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

        # 実行直前の停止確認。呼ぶ前なので未適用が確定し failed へ戻せる。
        # 承認はこの停止確認の後に1回だけ消費する (停止競合で誤消費0件。P0-02)。
        stop_reason = self._stop_check(task_id, stop_domain or identity["domain"], skill)
        if stop_reason:
            settle("failed", "effect_failed",
                   {"error": "stopped_before_call"}, result_json=None)
            return {"status": "stopped", "executed": False,
                    "task_id": task_id, "reason": stop_reason}
        try:
            self._consume_gate(gate_action, external_effect,
                               approval_store, approval_token, gate_config)
        except _GateHold as hold:
            settle("failed", "effect_failed",
                   {"error": "approval_not_consumed"}, result_json=None)
            return {"status": hold.status, "executed": False,
                    "task_id": task_id, "reason": hold.reason}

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
          True / (True, result)        : 適用済み -> confirmed
          NotApplied(...) / (NotApplied, None)
                                       : 未適用が確定 -> failed (証明つき)
          False / (False, None)        : 未適用と確定できない。dispatching・
                                         unknown・旧版 intent は unknown のまま。
                                         protocol=2 の dispatching 前 intent
                                         (未送信が確定) だけ failed にできる。
          None / (None, None)          : 不明 -> 状態を変えず reconciled=False
        それ以外 (文字列・数値・空list等) は TypeError で、未適用確定にしない。
        照会例外は伝播し、状態は変えない。

        dispatching (実行中) は照会結果で失敗にしない。回復担当が当該操作の
        リース資源と同じ資源で、より新しい epoch のリースを持つ場合だけ
        引き継いで照合できる。競合した照合 (更新0件) は reconciled=False で
        最新行を返し、イベント・revision を増やさない。
        """
        version = compute_input_version(input_version)
        key, identity = _resolve_identity(
            task_id, version, domain=domain, step=step, spec=spec,
            spec_hash=spec_hash, operation_key=operation_key,
            gate_action=gate_action)
        with self.ledger._read_conn() as conn:
            found = self._find_row(conn, task_id, version, key)
            current = self._row(found) if found is not None else None
        if current is None:
            raise KernelError(f"照合対象の効果がない: {task_id} {version}")
        self._check_identity(current, task_id, version, identity)
        status = current["status"]
        if status in ("confirmed", "failed"):
            return current | {"reconciled": False}
        bound = current.get("lease_resource") or ""
        if status in ("dispatching", "unknown"):
            # 実行中・結果不明の引継ぎは、元の操作が束縛した資源の、より新しい
            # 世代のリースだけ (P0-01)。dispatching は資源未束縛なら照合しない。
            # unknown でも、リースを渡すなら束縛資源・世代が一致していること。
            if status == "dispatching":
                if lease is None or lease.epoch <= (current.get("epoch") or 0) \
                        or not bound or lease.resource_id != bound:
                    return current | {"reconciled": False,
                                      "reason": "lease_not_bound_to_operation"}
            elif lease is not None or bound:
                if lease is None or lease.epoch <= (current.get("epoch") or 0) \
                        or (bound and lease.resource_id != bound):
                    return current | {"reconciled": False,
                                      "reason": "lease_not_bound_to_operation"}
        if status not in _UNRESOLVED:
            raise KernelError(f"未知の effect 状態のため保留: {status}")

        outcome = check_fn()  # 書込ロックの外で照会する
        applied, result, proof = self._parse_check(outcome)
        if applied is None:
            return current | {"reconciled": False}
        if applied is False:
            before_dispatch = status == "intent" \
                and (current.get("protocol") or 1) >= 2
            if not before_dispatch:
                if proof is None:
                    return current | {"reconciled": False,
                                      "reason": "negative_not_definitive"}
                if not proof.matches(current):
                    return current | {"reconciled": False,
                                      "reason": "proof_target_mismatch"}
                # 資源未束縛 (リース無しで実行された) 操作は、同一資源による
                # 回復の保証が無いため、未適用へは確定しない (P0-01)。
                if not bound or lease is None:
                    return current | {"reconciled": False,
                                      "reason": "resource_not_bound"}
                if proof.kind == "local_artifact_absent" and (
                        (current.get("scope") or "") != "local"
                        or (current.get("locality") or "") != "local_only"):
                    return current | {"reconciled": False,
                                      "reason": "proof_kind_not_allowed"}
                if not self._verify_proof(proof, current, lease):
                    return current | {"reconciled": False,
                                      "reason": "proof_unverified"}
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
        payload = {"effect_key": key, "input_version": version,
                   "attempt_no": current["attempts"], "applied": applied,
                   "status": new_status}
        if proof is not None:
            payload["proof_kind"] = proof.kind
            payload["proof_sha256"] = proof.digest()
        settled = self._transition(
            current["effect_key"], expected_status=status,
            attempt_no=current["attempts"],
            version=current["version"], new_status=new_status,
            task_id=task_id, lease=lease, event_type="effect_reconciled",
            epoch=current.get("epoch") or 0, payload=payload,
            result_json=result_json)
        if settled is None:
            with self.ledger._read_conn() as conn:
                latest = self._fetch(conn, current["effect_key"])
            return latest | {"reconciled": False}
        return settled | {"reconciled": True}

    def _verify_proof(self, proof: NotApplied, row: dict, lease: Lease) -> bool:
        """証明の実体を検証する。検証できないものは未適用にしない (P0-01)。

        original_terminated: 登録された検証器 (元処理の終了の実体確認) が
          True を返し、かつ照合者のリースが元の操作と同じ資源で、元世代より
          新しく、現在有効であること。検証器が無ければ未適用にしない。
        external_final_response: 登録された検証器が True を返すときだけ。
        local_artifact_absent: 呼出前に local_only として宣言された操作だけ。
        """
        extra = self.proof_verifiers.get(proof.kind)
        if extra is not None:
            try:
                if extra(proof, dict(row)) is not True:
                    return False
            except Exception:
                return False
        if proof.kind in ("external_final_response", "original_terminated"):
            # 実体検証器 (元処理の終了・外部の未適用応答) を必須にする。
            # リース世代だけでは外部で開始済みの処理の終了を証明できない。
            if extra is None:
                return False
        if proof.kind == "external_final_response":
            return True
        if proof.kind == "original_terminated":
            if lease.resource_id != (row.get("lease_resource") or "") \
                    or lease.epoch <= int(row.get("epoch") or 0) \
                    or proof.origin_epoch != int(row.get("epoch") or 0):
                return False
            try:
                self.ledger.validate_lease(lease)
            except KernelError:
                return False
            # P0-01: 外部操作 (local_only でない) は、元処理の終了確認だけでは
            # 外部サービス側の適用済みを見分けられない。外部で未適用を確認する
            # 検証器 (external_final_response) が別途 True を返すことを必須にする。
            if (row.get("locality") or "") != "local_only":
                ext_verifier = self.proof_verifiers.get(
                    "external_final_response")
                if ext_verifier is None:
                    return False
                try:
                    if ext_verifier(proof, dict(row)) is not True:
                        return False
                except Exception:
                    return False
            return True
        if proof.kind == "local_artifact_absent":
            # 照合側でも実関数の登録がある工程だけ未適用化できる。
            # 工程名だけの登録・新リース世代だけでは未適用にしない。
            return (row.get("locality") or "") == "local_only" \
                and (row.get("step") or "run") in self.local_builtin_callables
        return False

    @staticmethod
    def _parse_check(outcome):
        """(applied, result, proof)。不正な三値応答は TypeError で拒否する。"""
        if outcome is None:
            return None, None, None
        if isinstance(outcome, NotApplied):
            return False, None, outcome
        if type(outcome) is bool:
            return outcome, None, None
        if isinstance(outcome, tuple) and len(outcome) == 2:
            applied, result = outcome
            if applied is None:
                if result is not None:
                    raise TypeError("(None, result) は不正: 不明のとき結果は付けない")
                return None, None, None
            if isinstance(applied, NotApplied):
                if result is not None:
                    raise TypeError("未適用の確定に結果は付けられない")
                return False, None, applied
            if type(applied) is bool:
                if applied is False and result is not None:
                    raise TypeError("(False, result) は不正: 未適用に結果は付けない")
                return applied, result, None
        raise TypeError(
            "check_fn は True/False/None/NotApplied か (bool|None|NotApplied, result)"
            f" を返すこと: {outcome!r}")
