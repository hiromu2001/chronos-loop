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
    data = _load(store)
    data["grants"].append(grant)
    store.save_consent(data)
    return grant


def revoke_consent(store, grant_ids) -> int:
    """指定IDの許可を取り消す (安全側なので stdin からも可)。"""
    ids = {str(i) for i in grant_ids or ()}
    if not ids:
        return 0
    data = _load(store)
    count = 0
    for grant in data["grants"]:
        if grant.get("id") in ids and not grant.get("revoked"):
            grant["revoked"] = True
            count += 1
    if count:
        store.save_consent(data)
    return count


def invalidate_consent(store, *, kinds=None, targets=None) -> int:
    """条件に合う許可を失効させる (changed 検知・設定変更時)。"""
    data = _load(store)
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
    if count:
        store.save_consent(data)
    return count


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
    data = _load(store)
    for grant in data["grants"]:
        if grant.get("id") == grant_id:
            grant["used"] = True
    store.save_consent(data)


def public_grants(grants) -> list[dict]:
    """出力用 (対象と期限だけ。指紋などの内部情報は出さない)。"""
    return [{"id": g.get("id"), "kind": g.get("kind"),
             "targets": list(g.get("targets") or ()),
             "expires_at": g.get("expires_at"),
             "used": bool(g.get("used"))} for g in grants]
