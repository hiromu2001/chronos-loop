"""実行直前の共通ゲート (P0-02 / P0-04)。

Router・工程ワークフロー・相互批評・アダプター直接実行は、実行器を呼ぶ前に
必ずここを通る。ここで次を1か所で強制する。

- 実行要求 (``ExecutionRequest``) を変更不能な値として固定する: 本人・工程・
  操作ID・接続・モデル・思考量・本文のダイジェスト・データ分類・費用条件。
- 停止 (killswitch)。破損・不明形式も停止として扱う。
- 実行器の外部能力の宣言。宣言のない実行器は外部とみなす (fail closed)。
- 外部実行は承認 (gate_action) が必須で、承認が実際の本文・モデル・接続に
  束縛されていること。承認の消費は呼出の直前に1回だけ。
- 呼出直前の再確認 (preflight): 許可・実行ファイル同一性・確認状態などを
  呼出側が渡し、ここで最後に評価する。
- 送信前の操作ジャーナル (intent) と、結果の分類:
    ok / not_sent (代替してよい) / unknown (再送・代替しない) / blocked (保留)
  未送信と確認できる拒否 (上限など) だけ not_sent。それ以外の例外は結果不明。
  例外の文字列は保存・返却せず、型名だけを残す。
"""
from __future__ import annotations

import dataclasses
import hashlib
import sys
import time
from dataclasses import dataclass, replace
from typing import Any, Callable

from ..contracts.types import GATE_DENY, canonical, sha256_hex
from ..safety import exthold
from ..safety.enforce import check_before_effect, peek_before_effect
from ..safety.gate import classify, unrecognized_tags
from ..safety.tokens import REQUEST_BOUND_FIELDS
from .consent import ConsentAuthority
from .adapters import (DefinitiveUnavailable, ExecutorResult,
                       UnknownResultError, _normalize_executor_result,
                       safe_reason_code)
from .journal import OperationJournal


def body_digest(prompt: str) -> str:
    return hashlib.sha256(str(prompt).encode("utf-8")).hexdigest()


# ローカル宣言の信頼元 (P0-02)。実行器が自分で属性を付けただけでは信頼しない。
# ``mark_local`` を呼んだ (= 組み込み側が登録した) 実行器だけをローカルとして扱う。
_TRUSTED_LOCAL: dict[int, Callable] = {}

# mark_local を呼べる信頼済みモジュール (前方一致)。既定は本パッケージの
# 組み込み処理だけ。ホストが明示的に追加した接頭辞 (模擬試験の隔離環境など)
# だけが加わる。同一プロセス内の悪意あるコードそのものは防げないため、
# 外部コード・取得スキルの隔離は実隔離 (別プロセス・net/pid隔離) の層で行う。
TRUSTED_LOCAL_MODULES: set[str] = {"agent_large."}


# 最初の ExecGate を作った時点で信頼済みモジュールの登録を封印する (P0-02)。
# ローカル実行器の登録権限は、組み込みの初期化 (プロセス起動直後・実行器の使用前) に
# 限る。実行中に呼出可能な登録関数として残さない。
_TRUST_SEALED = False


def _seal_trust() -> None:
    global _TRUST_SEALED
    _TRUST_SEALED = True


def _frame_trusted(frame) -> bool:
    """呼出元が信頼済みの組み込み処理か (名前の接頭辞 + 実ファイルの場所)。

    ``__name__`` だけの偽装 (exec の globals など) は通さない。``agent_large.``
    はパッケージ自身のファイル、``tests.`` は出荷された tests のファイル。
    ホストが追加した他の接頭辞は名前一致だけ (追加できるのは信頼済みの
    呼出元だけ。trust_local_module 参照)。"""
    name = str(frame.f_globals.get("__name__", ""))
    for p in TRUSTED_LOCAL_MODULES:
        if not (name == p.rstrip(".") or name.startswith(p)):
            continue
        if p.startswith("agent_large"):
            if exthold.frame_in_package(frame):
                return True
        elif p.startswith("tests"):
            if exthold.frame_in_tests(frame):
                return True
        else:
            return True
    return False


def caller_is_trusted_builtin(depth: int = 2) -> bool:
    """``depth`` 段上の呼出元が信頼済みの組み込み処理か。"""
    try:
        return _frame_trusted(sys._getframe(depth))
    except Exception:  # pragma: no cover
        return False


def trust_local_module(prefix: str) -> None:
    """起動時の初期化だけが mark_local を許す信頼済みモジュール接頭辞を追加する。

    呼出元は ``agent_large`` 自身か、試験パッケージ (``tests``。unittest 読込済み
    のプロセス) だけ。任意のプラグイン・ライブラリは自分のモジュールを信頼済みに
    できない (Astra第6回前監査 P0-3)。最初の ExecGate が作られた後は
    PermissionError (封印済み)。"""
    try:
        frame = sys._getframe(1)
    except Exception:  # pragma: no cover
        raise PermissionError("信頼済みモジュールの登録元を確認できない")
    if not (exthold.frame_in_package(frame)
            or (exthold.frame_in_tests(frame) and "unittest" in sys.modules)):
        raise PermissionError(
            "信頼済みモジュールの登録は組み込み処理・試験だけ")
    if _TRUST_SEALED:
        raise PermissionError(
            "信頼済みモジュールの登録は初期化時に限る (封印済み)")
    prefix = str(prefix or "")
    if not prefix or prefix in ("agent_large", ""):
        raise ValueError("信頼済みモジュールの接頭辞が不正")
    TRUSTED_LOCAL_MODULES.add(prefix)


def require_trusted_local_fn(fn: Callable, depth: int = 3) -> None:
    """信頼済みの呼出元が、信頼済みモジュールで定義された関数を登録するときだけ通す。

    ``mark_local`` と、カーネルの組み込み工程登録 (register_local_builtin /
    local_builtin_steps) の共通検査。自己宣言だけでは信頼登録できない。"""
    if not caller_is_trusted_builtin(depth):
        raise PermissionError(
            "ローカル組み込みの登録は信頼済みの組み込み処理だけが行える")
    fn_module = str(getattr(fn, "__module__", "") or "")
    if not any(fn_module == p.rstrip(".") or fn_module.startswith(p)
               for p in TRUSTED_LOCAL_MODULES):
        raise PermissionError(
            "信頼済みモジュール以外で定義された実行器はローカル登録できない")
    code = getattr(fn, "__code__", None)
    if code is None:
        # 通常の関数・メソッド以外 (属性を差し込んだ呼出可能オブジェクトなど) は、
        # 定義元ファイルを確認できないためローカル登録しない。
        raise PermissionError(
            "定義元ファイルを確認できない実行器はローカル登録できない")
    # 定義元ファイルも照合する (関数の __module__ だけの偽装を通さない)。
    # 実在するファイルで、かつ所属モジュール自身のファイルであること
    # (compile のファイル名偽装を通さない。Opus第6回事前監査 OPUS6-C4)。
    fname = getattr(code, "co_filename", "")
    root = None
    if fn_module.startswith("agent_large"):
        root = exthold._PKG_ROOT
    elif fn_module.startswith("tests"):
        root = exthold._TESTS_ROOT
    if root is not None:
        if not exthold._file_under(fname, root):
            raise PermissionError(
                "パッケージ・tests 外のファイルで定義された実行器は"
                "ローカル登録できない")
        if not exthold.code_file_is_module_file(fname, fn_module):
            raise PermissionError(
                "定義元ファイルがモジュールの実ファイルと一致しない実行器は"
                "ローカル登録できない")


def mark_local(fn: Callable) -> Callable:
    """組み込み側が「この実行器は外部へ送らない (ローカル処理だけ)」と登録する。

    登録できるのは信頼済みモジュール (``TRUSTED_LOCAL_MODULES``) の呼出だけ
    (P0-02)。それ以外の呼出は PermissionError で、外部扱いのまま。
    実行器の属性を直接書き換えても信頼されない (登録簿に載るのはここだけ)。"""
    require_trusted_local_fn(fn, depth=3)
    fn.chronos_external = False
    _TRUSTED_LOCAL[id(fn)] = fn
    return fn


def mark_external(fn: Callable) -> Callable:
    """この実行器は外部へ送る (送る可能性がある) と宣言する。"""
    fn.chronos_external = True
    _TRUSTED_LOCAL.pop(id(fn), None)
    return fn


def capability_of(executor: Callable) -> bool | None:
    """True=外部 / False=ローカル / None=宣言なし (外部として扱う)。

    False (ローカル) は mark_local で登録した実行器だけ。自己申告の属性だけの
    実行器は宣言なし (外部) として扱う。"""
    declared = getattr(executor, "chronos_external", None)
    if declared is False:
        return False if _TRUSTED_LOCAL.get(id(executor)) is executor else None
    return declared


class SpecUnserializable(ValueError):
    """実際に渡すモデル設定を直列化できない (型名だけのダイジェストにしない)。"""


def spec_digest(spec: Any) -> str:
    """実際に実行器へ渡すモデル設定 (spec) のダイジェスト。

    直列化できない仕様は型名だけのダイジェストに格下げせず SpecUnserializable
    で拒否する (別の設定が同じダイジェストになるのを防ぐ。P0-02)。"""
    try:
        if dataclasses.is_dataclass(spec) and not isinstance(spec, type):
            data = dataclasses.asdict(spec)
        elif isinstance(spec, dict):
            data = spec
        else:
            raise SpecUnserializable(type(spec).__name__)
        return sha256_hex(canonical(data))
    except SpecUnserializable:
        raise
    except Exception as exc:
        raise SpecUnserializable(type(spec).__name__) from exc


_FALLBACK_ALLOWED = frozenset({
    "unavailable", "not_sent", "limited", "rate_limited", "quota_exhausted",
    "disabled", "executor_missing", "binary_changed"})


def _spec_field(spec: Any, name: str):
    """辞書形式の spec だけ接続・モデルを照合する (型付き spec は別名を持つ)。"""
    if isinstance(spec, dict):
        return spec.get(name)
    return None


@dataclass(frozen=True)
class ExecutionRequest:
    """実行直前に固定する要求。承認・ジャーナル・監査はこの値に束縛する。"""

    user_id: str
    stage: str
    operation_id: str
    connection: str
    model: str
    effort: str | None
    body_sha256: str
    data_class: str = "general"
    cost_condition: str = "free"
    spec_sha256: str = ""     # 実際のモデル設定。空なら ExecGate が実 spec から埋める

    def fields(self) -> dict:
        """承認に束縛する全フィールド (tokens.REQUEST_BOUND_FIELDS と同じ並び)。"""
        return {f: getattr(self, f) for f in REQUEST_BOUND_FIELDS}

    def digest(self) -> str:
        return sha256_hex(canonical(self.fields()))


def bind_request(action: dict, request: ExecutionRequest) -> dict:
    """承認用 gate_action を実行要求全体へ束縛した形にする (P0-02)。

    承認トークンは ``issue_for_action(bind_request(action, request))`` で発行する。
    本人・工程・操作ID・接続・モデル・思考量・本文・データ分類・費用条件・実モデル設定の
    どれが変わっても束縛が変わり、既発行のトークンは通らない。"""
    bound = dict(action)
    bound.update(request.fields())
    return bound


def bind_action(action: dict, *, request: ExecutionRequest | None = None,
                prompt: str | None = None, model: str | None = None,
                connection: str | None = None) -> dict:
    """``bind_request`` の別名。``request`` を渡すと全体に束縛する。

    prompt / model / connection だけの部分束縛は、ExecGate が
    ``approval_binding_incomplete`` として拒否する (承認が一部の項目にしか
    束縛されていないため)。"""
    if request is not None:
        return bind_request(action, request)
    bound = dict(action)
    if prompt is not None:
        bound["body_sha256"] = body_digest(prompt)
    if model is not None:
        bound["model"] = model
    if connection is not None:
        bound["connection"] = connection
    return bound


_MISMATCH_NAMES = {"body_sha256": "body", "spec_sha256": "spec"}


def check_binding(gate_action: dict, request: ExecutionRequest) -> str:
    """承認対象が実際の呼出と全項目で一致するか。空文字なら一致。"""
    if not isinstance(gate_action, dict):
        return "approval_binding_missing"
    for name in REQUEST_BOUND_FIELDS:
        if name not in gate_action:
            return "approval_binding_incomplete"
    for name in REQUEST_BOUND_FIELDS:
        if gate_action.get(name) != getattr(request, name):
            return f"approval_{_MISMATCH_NAMES.get(name, name)}_mismatch"
    return ""


@dataclass
class GuardResult:
    kind: str                 # ok / not_sent / unknown / blocked
    reason: str = ""
    answer: Any = None
    until: Any = None         # 上限拒否の解除予定
    error_type: str = ""
    called: bool = False      # 実行器を呼んだか
    approval_consumed: bool = False

    @property
    def ok(self) -> bool:
        return self.kind == "ok"


class ExecGate:
    """実行器を呼ぶ唯一の入口。呼出側は gate.run(...) を使う。"""

    def __init__(self, *, killswitch=None, domain: str = "", skill: str = "",
                 journal: OperationJournal | None = None,
                 approval_store=None, gate_config=None,
                 clock: Callable[[], float] = time.time,
                 require_stop_target: bool | None = None):
        self.killswitch = killswitch
        self.domain = domain
        self.skill = skill
        # 停止対象 (分野) を解決できない実行を保留する (Astra第5回)
        # 既定は停止装置があるとき有効 (Router と同じ。Astra第6回前監査 P0-4)
        self.require_stop_target = (killswitch is not None
                                    if require_stop_target is None
                                    else bool(require_stop_target))
        self.journal = journal
        self.approval_store = approval_store
        self.gate_config = gate_config
        self._clock = clock
        _seal_trust()

    # -- 停止 ------------------------------------------------------------
    def _stopped(self) -> str:
        if self.killswitch is None:
            return ""
        try:
            ok, reason = self.killswitch.check_automatic(
                self.domain or "", self.skill or "",
                require_target=self.require_stop_target)
        except Exception:
            return "stop_state_unreadable"
        return "" if ok else (reason or "stopped")

    def run(self, request: ExecutionRequest, executor: Callable, spec: Any,
            prompt: str, *, gate_action: dict | None = None,
            approval_token: str = "", external_effect: bool = False,
            preflight: Callable[[], tuple[str, str] | None] | None = None,
            approval_store=None, gate_config=None,
            consent_verifier: "ConsentAuthority | None" = None,
            data_tags=None, exclusive_prefix: str = "",
            adapter_id: str = "", inflight_prefix: str = "") -> GuardResult:
        """実行器を呼ぶ唯一の入口。

        承認の省略は ``consent_verifier`` が ``ConsentAuthority`` (信頼済みの許可
        保存先を ExecGate 自身が読んで検証する照合器) の場合だけ。関数・真偽値・
        その他の自己申告は検証にならず保留する (P0-02)。許可は要求の確認時と、
        実行開始の確定時 (``begin_send``。取消し・失効と同じ排他更新) の2回、
        ゲート自身が保存先から読み直して検証する。
        ``adapter_id`` は実行器の登録ID (AdapterRegistry が渡す)。設定上の接続が
        そのアダプターのものかを照合する。
        """
        store = approval_store if approval_store is not None \
            else self.approval_store
        config = gate_config if gate_config is not None else self.gate_config
        if consent_verifier is not None \
                and type(consent_verifier) is not ConsentAuthority:
            # 関数・真偽値などの自己申告は検証にならない (承認の省略に使えない)
            return GuardResult("blocked", "consent_unverifiable")
        # 1. 要求の完全性: 本文・実モデル設定は実際に渡すものと一致すること
        if not request.operation_id or not request.stage or not request.model:
            return GuardResult("blocked", "request_incomplete")
        if request.body_sha256 != body_digest(prompt):
            return GuardResult("blocked", "request_body_mismatch")
        try:
            actual_spec = spec_digest(spec)
        except SpecUnserializable:
            return GuardResult("blocked", "request_spec_unserializable")
        if request.spec_sha256 and request.spec_sha256 != actual_spec:
            return GuardResult("blocked", "request_spec_mismatch")
        # 実際に呼ぶ接続・モデルと要求の一致 (承認済み対象と実行先のずれを防ぐ)。
        # 辞書形式の仕様は接続・モデルの欠落でも照合を通さない (P0-02)。
        capability = capability_of(executor)
        external_exec = (capability is not False) or external_effect \
            or gate_action is not None
        for name in ("connection", "model"):
            actual = _spec_field(spec, name)
            if isinstance(spec, dict) and external_exec \
                    and actual in (None, ""):
                return GuardResult("blocked", "request_spec_incomplete")
            if actual not in (None, "") and str(actual) != getattr(request, name):
                return GuardResult("blocked", f"request_{name}_mismatch")
        request = replace(request, spec_sha256=actual_spec)
        # 2. 停止
        stopped = self._stopped()
        if stopped:
            return GuardResult("blocked", f"stopped:{stopped}")
        # 3. 外部能力。宣言なしは外部として扱う
        external = external_exec
        # 公開版は外部実行をコード上で保留する (Astra第5回 C-1)。実行器・
        # ジャーナル・承認の消費へは進まず、実行器は0回しか呼ばない。
        if external and exthold.external_held():
            return GuardResult("blocked", exthold.HOLD_REASON)
        tags_now = list(data_tags if data_tags is not None
                        else _tags_of(request.data_class))
        # 実際の本文・分類から審査対象を作り、全経路で HARD_DENY を適用する
        # (呼出側が渡した gate_action の payload だけを見ない。P0-02)。
        unrecognized = False
        if external:
            screened = classify({
                "action": "external_send", "destination": "external_ai",
                "data_tags": tags_now, "payload": prompt}, config)
            if screened.decision == GATE_DENY:
                return GuardResult("blocked", f"gate_denied:{screened.reason}")
            unrecognized = bool(unrecognized_tags(tags_now, config))
        consent_ok = False
        if external and consent_verifier is not None:
            consent_ok = self._consent(consent_verifier, request, adapter_id)
            if not consent_ok:
                return GuardResult("blocked", "consent_not_verified")
        needs_approval = external and (not consent_ok or unrecognized)
        if needs_approval:
            if gate_action is None:
                return GuardResult("blocked", "gate_required")
            mismatch = check_binding(gate_action, request)
            if mismatch:
                return GuardResult("blocked", mismatch)
            allowed, status, result = peek_before_effect(
                gate_action, external_effect=True, store=store,
                token=approval_token, config=config,
                now=float(self._clock()))
            if not allowed:
                why = result.reason if result else "gate_action required"
                return GuardResult("blocked", f"{status}:{why}")
        # 4. 呼出直前の再確認 (許可・同一性・確認状態など)
        verdict = self._preflight(preflight)
        if verdict is not None:
            return verdict
        # 5. 送信前の操作意図を永続化。未解決の同一操作・同一工程は再送しない。
        #    外部へ送る実行は、永続ジャーナルがなければ実行しない (P0-04)。
        journal_id = request.operation_id
        if self.journal is None and external:
            return GuardResult("blocked", "journal_required")
        attempt_no = 0
        reservation_id = ""
        if self.journal is not None:
            try:
                # 予約ID・試行番号は1回の排他更新で払い出す (P0-04)。
                rsv = self.journal.reserve(
                    journal_id, body_sha256=request.body_sha256,
                    target=request.model, stage=request.stage,
                    exclusive_prefix=exclusive_prefix,
                    inflight_prefix=inflight_prefix)
            except Exception:
                return GuardResult("blocked", "journal_unavailable")
            before = rsv["before"]
            if before in ("intent", "unknown", "conflict"):
                return GuardResult("unknown", "unknown_result_unresolved")
            if before == "completed":
                return GuardResult("blocked", "operation_already_completed")
            if before == "sibling_completed":
                return GuardResult("blocked", "stage_already_completed")
            if before not in ("new", "not_sent"):
                return GuardResult("blocked", "journal_state_invalid")
            attempt_no = int(rsv["attempt"])
            reservation_id = str(rsv["reservation_id"])
        # 6. 実行開始の確定 (P0-02): 予約後に、停止・許可・取消し・利用枠・時計を
        #    もう一度確認する。待機中に失効・取消しされた承認や許可は使わない。
        #    許可は ConsentAuthority.begin_send が取消し・失効と同じ排他更新で確定する。
        def held(reason, why):
            self._mark_not_sent(journal_id, why, attempt_no, reservation_id)
            return GuardResult("blocked", reason)

        stopped = self._stopped()
        if stopped:
            return held(f"stopped:{stopped}", "stopped")
        verdict = self._preflight(preflight)
        if verdict is not None:
            self._mark_not_sent(journal_id, verdict.reason or "preflight",
                                attempt_no, reservation_id)
            return verdict
        consumed = False
        if needs_approval:
            allowed, status, result = check_before_effect(
                gate_action, external_effect=True, store=store,
                token=approval_token, config=config,
                now=float(self._clock()), consume=True)
            if not allowed:
                self._mark_not_sent(journal_id, "approval_not_consumed",
                                    attempt_no, reservation_id)
                why = result.reason if result else "gate_action required"
                return GuardResult("blocked", f"{status}:{why}")
            consumed = True
        elif external and consent_verifier is not None:
            if not consent_verifier.begin_send(request, adapter_id=adapter_id):
                return held("consent_not_verified", "consent_not_verified")
        # 停止は最後にもう一度 (許可確定との間に停止された場合は呼ばない)
        stopped = self._stopped()
        if stopped:
            return held(f"stopped:{stopped}", "stopped")
        # 7. 呼出と結果の分類
        mark_args = dict(attempt_no=attempt_no, reservation_id=reservation_id)
        try:
            raw = executor(spec, prompt)
        except DefinitiveUnavailable as exc:
            if exc.sent:
                return self._unknown(journal_id, type(exc).__name__, consumed,
                                     **mark_args)
            # 未登録の理由コードは、戻り値経由と同じく代替しない (OPUS6-C5)
            reason = safe_reason_code(exc.reason_code) \
                if getattr(exc, "reason_registered", True) is True \
                else "reason_unregistered"
            return self._not_sent_result(
                journal_id, reason, consumed,
                until=getattr(exc, "until", None), **mark_args)
        except UnknownResultError as exc:
            return self._unknown(journal_id, type(exc).__name__, consumed,
                                 **mark_args)
        except Exception as exc:  # 型名だけ残す。文字列は保存しない
            return self._unknown(journal_id, type(exc).__name__, consumed,
                                 **mark_args)
        try:
            result_obj: ExecutorResult = _normalize_executor_result(raw)
        except Exception:
            # 結果型が不正 (欠落・矛盾・未知状態) は結果不明 (P0-04)
            return self._unknown(journal_id, "invalid_result", consumed,
                                 **mark_args)
        if result_obj.ok:
            if self.journal is not None and not self.journal.mark(
                    journal_id, "completed", attempt=attempt_no,
                    reservation_id=reservation_id):
                return GuardResult("unknown", "journal_update_conflict",
                                   called=True, approval_consumed=consumed)
            return GuardResult("ok", answer=result_obj.answer, called=True,
                               approval_consumed=consumed)
        if result_obj.unknown or result_obj.sent is not False:
            return self._unknown(journal_id, "unknown_result", consumed,
                                 reason=safe_reason_code(
                                     result_obj.reason_code, "unknown_result"),
                                 **mark_args)
        raw_reason = str(result_obj.reason_code or "").strip()
        reason = safe_reason_code(raw_reason, "unavailable")
        if raw_reason and safe_reason_code(raw_reason, "") == "":
            # 許可リストにない理由コードは、代替を許す理由に変換しない (C-2③)。
            # 未送信として記録し、代替せず保留で返す。
            reason = "reason_unregistered"
        return self._not_sent_result(
            journal_id, reason, consumed, held=result_obj.status == "held",
            **mark_args)

    def _not_sent_result(self, journal_id, reason, consumed, *, until=None,
                         held=False, attempt_no=0, reservation_id="") \
            -> GuardResult:
        """未送信が確実な結果。代替を許す理由だけ not_sent。

        認証失効・許可なしなどの代替禁止理由や、実行器自身の保留 (held) は、
        未送信として記録したうえで代替せず保留として返す (P0-04)。"""
        if not self._mark_not_sent(journal_id, reason, attempt_no,
                                   reservation_id):
            return GuardResult("unknown", "journal_update_conflict",
                               called=True, approval_consumed=consumed)
        if held or reason not in _FALLBACK_ALLOWED:
            return GuardResult("blocked", reason, called=True,
                               approval_consumed=consumed)
        return GuardResult("not_sent", reason, until=until, called=True,
                           approval_consumed=consumed)

    @staticmethod
    def _consent(authority, request, adapter_id: str = "") -> bool:
        """ゲート自身が保存先から許可を読んで検証する。例外・不一致は未確認。"""
        try:
            return authority.verify(request, adapter_id=adapter_id) is True
        except Exception:
            return False

    @staticmethod
    def _preflight(preflight) -> "GuardResult | None":
        if preflight is None:
            return None
        try:
            verdict = preflight()
        except Exception:
            return GuardResult("blocked", "preflight_error")
        if verdict is None:
            return None
        kind, reason = verdict
        if kind not in ("blocked", "not_sent"):
            kind = "blocked"
        return GuardResult(kind, safe_reason_code(reason))

    def _mark_not_sent(self, journal_id, reason, attempt_no=0,
                       reservation_id="") -> bool:
        if self.journal is None:
            return True
        return bool(self.journal.mark(journal_id, "not_sent", reason=reason,
                                      attempt=attempt_no,
                                      reservation_id=reservation_id))

    def _unknown(self, journal_id, error_type, consumed, reason="unknown_result",
                 attempt_no=0, reservation_id=""):
        if self.journal is not None:
            self.journal.mark(journal_id, "unknown", error_type=error_type,
                              attempt=attempt_no,
                              reservation_id=reservation_id)
        return GuardResult("unknown", reason, error_type=error_type,
                           called=True, approval_consumed=consumed)


def _tags_of(data_class: str) -> list[str]:
    if not data_class or data_class == "general":
        return []
    return [t for t in str(data_class).split(",") if t]


__all__ = ["ExecGate", "SpecUnserializable", "trust_local_module",
           "TRUSTED_LOCAL_MODULES", "ExecutionRequest", "GuardResult", "body_digest",
           "bind_action", "bind_request", "check_binding", "mark_local",
           "mark_external", "capability_of", "spec_digest"]
