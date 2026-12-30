"""段階制の許可 (consent) 管理。

許可は3段階に分ける。段階ごとに本人の明示許可が要る。

- ``local_probe``: 本人が選んだ系統の既知CLI実行ファイルが PATH 上に
  あるか stat するだけ (起動・ログイン・通信はしない)。1回限り・15分。
- ``auth_check``: アダプターが決めた読み取り専用の状態確認だけ起動する
  (ログインはしない)。
- ``send``: 外部AIへプロンプトを送ってよい。

許可を付与できるのはホスト (Muse) が本人の発言を受けて組み立てる
argv (``--host-consent``) だけ。stdin JSON の自己申告 (``approved`` 等)
や import / export では許可は生まれず、運ばれもしない。取り消しだけは
安全側の操作として stdin からも受け付ける。

許可は VM 内ファイル (``consent.local.json``、0600) だけで管理し、
export しない。接続の adapter / billing が変わる、実行ファイルの
同一性が変わる (``changed``)、import する、取り消す、のいずれかで
失効する。``send`` は ``allow_metered`` の変更でも失効する。
"""
from __future__ import annotations

import time
import uuid

CONSENT_KINDS = ("local_probe", "auth_check", "send")
FAMILIES = ("chatgpt", "claude", "google", "other")
LOCAL_PROBE_TTL_SECONDS = 15 * 60

__all__ = [
    "CONSENT_KINDS", "FAMILIES", "LOCAL_PROBE_TTL_SECONDS",
    "parse_host_consent", "grant_consent", "revoke_consent",
    "invalidate_consent", "valid_grants", "find_grant", "consume_grant",
    "claim_grant", "ConsentAuthority",
    "public_grants",
]


def parse_host_consent(specs) -> list[tuple[str, list[str]]]:
    """argv の ``kind:target,target`` 形式を解析する。不正なら ValueError。"""
    out = []
    for spec in specs or ():
        if not isinstance(spec, str) or ":" not in spec:
            raise ValueError(f"host-consent の形式が不正: {spec!r}")
        kind, _, rest = spec.partition(":")
        kind = kind.strip()
        targets = [t.strip() for t in rest.split(",") if t.strip()]
        if kind not in CONSENT_KINDS:
            raise ValueError(f"未知の許可種別: {kind!r}")
        if not targets:
            raise ValueError(f"許可の対象が空: {spec!r}")
        if kind == "local_probe":
            unknown = [t for t in targets if t not in FAMILIES]
            if unknown:
                raise ValueError(f"未知の系統: {unknown}")
        out.append((kind, targets))
    return out


def _fingerprint(profile, kind: str, connection_id: str) -> dict:
    conn = ((profile or {}).get("connections") or {}).get(connection_id) or {}
    fp = {"adapter": conn.get("adapter"), "billing": conn.get("billing")}
    if kind == "send":
        fp["allow_metered"] = bool((profile or {}).get("allow_metered"))
    return fp


def _load(store) -> dict:
    data = store.load_consent() or {}
    grants = data.get("grants")
    return {"grants": grants if isinstance(grants, list) else []}


def _update(store, fn):
    """許可ファイルの読取・変更・保存を1つの排他的な更新にする (P0-03)。

    取消し・付与・失効・単回消費が互いに上書きしない。fn(data) は
    data["grants"] を直接書き換える。排他更新のない保存先は従来どおり。"""
    update = getattr(store, "update_local_state", None)
    if callable(update):
        def wrapped(raw):
            grants = raw.get("grants")
            raw["grants"] = grants if isinstance(grants, list) else []
            return fn(raw)
        return update("consent", wrapped)
    data = _load(store)
    result = fn(data)
    store.save_consent(data)
    return result


def grant_consent(store, kind: str, targets, profile, *, now=None) -> dict:
    """許可を1件記録する。呼び出しは argv 経由のホスト判断だけに限る。"""
    if kind not in CONSENT_KINDS:
        raise ValueError(f"未知の許可種別: {kind!r}")
    now = time.time() if now is None else float(now)
    targets = [str(t) for t in targets]
    grant = {
        "id": "consent-" + uuid.uuid4().hex[:16],
        "kind": kind,
        "targets": targets,
        "granted_at": now,
        "expires_at": now + LOCAL_PROBE_TTL_SECONDS
                      if kind == "local_probe" else None,
        "profile_revision": (profile or {}).get("revision"),
        "fingerprints": ({t: _fingerprint(profile, kind, t) for t in targets}
                         if kind != "local_probe" else {}),
        "used": False,
        "revoked": False,
    }
    _update(store, lambda data: data["grants"].append(grant))
    return grant


def revoke_consent(store, grant_ids) -> int:
    """指定IDの許可を取り消す (安全側なので stdin からも可)。排他的に更新する。"""
    ids = {str(i) for i in grant_ids or ()}
    if not ids:
        return 0

    def apply(data):
        count = 0
        for grant in data["grants"]:
            if grant.get("id") in ids and not grant.get("revoked"):
                grant["revoked"] = True
                count += 1
        return count
    return _update(store, apply)


def invalidate_consent(store, *, kinds=None, targets=None) -> int:
    """条件に合う許可を失効させる (changed 検知・設定変更時)。"""
    def apply(data):
        count = 0
        for grant in data["grants"]:
            if grant.get("revoked") or grant.get("used"):
                continue
            if kinds is not None and grant.get("kind") not in kinds:
                continue
            if targets is not None and not (
                    set(grant.get("targets") or ()) & set(targets)):
                continue
            grant["revoked"] = True
            count += 1
        return count
    return _update(store, apply)


def _is_valid(grant, profile, now: float) -> bool:
    if grant.get("revoked") or grant.get("used"):
        return False
    expires = grant.get("expires_at")
    if expires is not None and now > float(expires):
        return False
    kind = grant.get("kind")
    if kind in ("auth_check", "send"):
        # adapter / billing (send は allow_metered も) が付与時と
        # 変わっていたら失効として扱う。
        for target, fp in (grant.get("fingerprints") or {}).items():
            if _fingerprint(profile, kind, target) != fp:
                return False
    return True


def valid_grants(store, profile, *, now=None, kind=None) -> list[dict]:
    now = time.time() if now is None else float(now)
    return [g for g in _load(store)["grants"]
            if (kind is None or g.get("kind") == kind)
            and _is_valid(g, profile, now)]


def find_grant(store, profile, kind: str, target: str, *, now=None):
    """対象をカバーする有効な許可を1件返す。無ければ None。"""
    for grant in valid_grants(store, profile, now=now, kind=kind):
        if str(target) in (grant.get("targets") or ()):
            return grant
    return None


def consume_grant(store, grant_id: str) -> None:
    """1回限りの許可 (local_probe) を使用済みにする。"""
    def apply(data):
        for grant in data["grants"]:
            if grant.get("id") == grant_id:
                grant["used"] = True
    _update(store, apply)


def claim_grant(store, profile, grant_id: str, *, now=None) -> bool:
    """単回の許可を、探索の前に原子的に取得する (P0-03)。

    排他の下で「まだ有効・未使用・未取消し・未失効」を確認して使用済みにする。
    同時に2つの検出が走っても、取得できるのは1つだけ。取消しとも競合しない。
    取得できたら True。"""
    now = time.time() if now is None else float(now)

    def apply(data):
        for grant in data["grants"]:
            if grant.get("id") != grant_id:
                continue
            if not _is_valid(grant, profile, now):
                return False
            grant["used"] = True
            return True
        return False
    return _update(store, apply)


def public_grants(grants) -> list[dict]:
    """出力用 (対象と期限だけ。指紋などの内部情報は出さない)。"""
    return [{"id": g.get("id"), "kind": g.get("kind"),
             "targets": list(g.get("targets") or ()),
             "expires_at": g.get("expires_at"),
             "used": bool(g.get("used"))} for g in grants]


class ConsentAuthority:
    """実行直前の共通ゲートが自分で読む送信許可の照合器 (P0-02)。

    呼出側が渡した「許可ずみ」の判定関数・真偽値ではなく、信頼済みの許可保存先
    (``store``) の記録を、最新の設定 (``profile_provider``) と突き合わせて
    ゲート自身が検証する。ExecGate が受け付ける許可検証はこのクラス (継承なし)
    だけで、関数形式は未検証として保留される。

    照合する項目: 許可の存在・有効 (未取消し・未失効・未使用でない)・接続ID・
    設定上の接続とモデル・アダプター (実行器の登録IDが分かるとき)・利用者・
    費用条件 (従量は allow_metered が有効なときだけ)。許可の世代は許可ID。
    ``begin_send`` は実行開始の確定で、取消し・失効・import と同じ排他更新の中で
    もう一度検証して送信記録を残す (確定の前後が一意に決まる)。
    """

    __slots__ = ("_store", "_provider", "_user_id", "_clock")

    def __init__(self, store, profile_provider, *, user_id: str = "",
                 clock=time.time):
        if not callable(profile_provider):
            raise TypeError("profile_provider は設定を返す呼出可能なもの")
        self._store = store
        self._provider = profile_provider
        self._user_id = str(user_id or "")
        self._clock = clock

    def _profile(self):
        try:
            profile = self._provider()
        except Exception:
            return None
        return profile if isinstance(profile, dict) else None

    def _shape_ok(self, profile, request, adapter_id: str) -> bool:
        if self._user_id and str(request.user_id) != self._user_id:
            return False
        connection = str(request.connection or "")
        model = str(request.model or "")
        op_id = str(getattr(request, "operation_id", "") or "")
        body_sha = str(getattr(request, "body_sha256", "") or "")
        if not connection or not model or not op_id or not body_sha:
            return False
        conns = profile.get("connections")
        conn = conns.get(connection) if isinstance(conns, dict) else None
        if conn is None:
            return False
        if adapter_id:
            conn_adapter = conn if isinstance(conn, str) \
                else str((conn or {}).get("adapter") or connection)
            if conn_adapter != str(adapter_id):
                return False
        cands = profile.get("candidates")
        models = {str(c.get("model")) for c in (cands or {}).values()
                  if isinstance(c, dict) and c.get("connection") == connection
                  and c.get("model") is not None}
        if models and model not in models:
            return False
        cost = str(getattr(request, "cost_condition", "") or "")
        billing = str((conn or {}).get("billing") or "unknown") \
            if isinstance(conn, dict) else "unknown"
        if billing == "unknown":
            return False
        if (billing == "metered" or cost == "metered") \
                and not bool(profile.get("allow_metered")):
            return False
        return True

    def verify(self, request, *, adapter_id: str = "") -> bool:
        """読取りだけの事前確認。例外・欠落・不一致はすべて未承認。"""
        try:
            profile = self._profile()
            if profile is None or not self._shape_ok(profile, request,
                                                     adapter_id):
                return False
            return find_grant(self._store, profile, "send",
                              str(request.connection),
                              now=float(self._clock())) is not None
        except Exception:
            return False

    def begin_send(self, request, *, adapter_id: str = "") -> str:
        """実行開始の確定。排他更新の中で再検証し、許可IDを返す (空なら不可)。"""
        try:
            profile = self._profile()
            if profile is None or not self._shape_ok(profile, request,
                                                     adapter_id):
                return ""
            now = float(self._clock())
            connection = str(request.connection)
            op_id = str(request.operation_id)
            send_record = {
                "op_id": op_id,
                "body_sha256": str(getattr(request, "body_sha256", "") or ""),
                "model": str(getattr(request, "model", "") or ""),
                "effort": getattr(request, "effort", None),
                "adapter_id": str(adapter_id or ""),
                "cost_condition": str(getattr(request, "cost_condition", "") or ""),
                "at": now,
            }

            def apply(data):
                for grant in data["grants"]:
                    if grant.get("kind") != "send" or not _is_valid(
                            grant, profile, now):
                        continue
                    if connection not in (grant.get("targets") or ()):
                        continue
                    sends = grant.setdefault("sends", [])
                    sends.append(send_record)
                    del sends[:-50]
                    return str(grant.get("id") or "")
                return ""
            return str(_update(self._store, apply) or "")
        except Exception:
            return ""
