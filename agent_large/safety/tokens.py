"""SAF-01 承認トークン束縛: 操作・宛先・内容のSHA一致時のみ許可・ワンタイム・期限付き。

トークン平文は発行時に1回だけ返し、保存するのは SHA-256 ハッシュのみ。
HARD_DENY はトークンでも通過できない(gate.classify が先に判定する)。
"""
from __future__ import annotations
import fcntl, json, os, secrets, time
from pathlib import Path

from ..contracts.types import GATE_ALLOW, GATE_DENY, GATE_HOLD, GateResult, canonical, sha256_hex
from .gate import GateConfig, classify, normalize_operation, normalize_tag


def payload_sha(payload) -> str:
    if isinstance(payload, (bytes, bytearray)):
        return sha256_hex(bytes(payload))
    if isinstance(payload, str):
        return sha256_hex(payload.encode())
    return sha256_hex(canonical(payload))


# 実行要求に束縛するフィールド (P0-02)。action に含まれていれば承認の束縛に入る。
# ExecGate は実行要求から全フィールドを必ず埋めさせ、承認時と消費時で同じ値を要求する。
REQUEST_BOUND_FIELDS = ("user_id", "stage", "operation_id", "connection", "model",
                        "effort", "body_sha256", "data_class", "cost_condition",
                        "spec_sha256")


def action_binding(action, config: GateConfig | None = None) -> dict:
    """承認の束縛対象。操作名・宛先・データ分類・内容(自由文+ペイロード)をすべて含める。
    どれか1つでも変われば別の束縛になり、既発行トークンは通らない。"""
    config = config or GateConfig()
    if not isinstance(action, dict):
        action = {"text": str(action)}
    dests = []
    for k in ("destination", "dest", "to", "recipient", "recipients", "url", "endpoint",
              "host", "target"):
        v = action.get(k)
        if v not in (None, ""):
            dests.append([k, sorted(str(x).strip().lower() for x in
                                    (v if isinstance(v, (list, tuple, set)) else [v]))])
    bound = {f: action.get(f) for f in REQUEST_BOUND_FIELDS if f in action}
    out = {
        "operation": normalize_operation(action.get("action", "")),
        "destinations": sorted(dests),
        "data_tags": sorted(normalize_tag(t, config) for t in (action.get("data_tags") or [])),
        "content_sha256": payload_sha({
            "text": str(action.get("text", "")), "description": str(action.get("description", "")),
            "payload": action.get("payload", "")}),
    }
    if bound:  # 実行要求の束縛を含める (本文・モデル・接続・本人・操作ID等)
        out["request"] = bound
    return out


class ApprovalTokenStore:
    """ファイル永続ストア。root は呼び出し側指定(本番/一時)。同一rootの同時消費を flock で直列化。"""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "approval-tokens.json"

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text())
        except (ValueError, OSError) as exc:
            # 破損を「承認0件」として上書きしない。呼び出し側は保留に倒す。
            raise ValueError("approval token store is corrupt; refusing") from exc
        if not isinstance(data, dict):
            raise ValueError("approval token store is corrupt; refusing")
        return data

    def _save(self, data: dict) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True))
        os.replace(tmp, self.path)

    def issue(self, payload, category: str, ttl_seconds: float = 3600, now: float | None = None) -> str:
        now = time.time() if now is None else now
        token = secrets.token_urlsafe(32)
        with open(self.root / ".lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            data[sha256_hex(token.encode())] = {
                "payload_sha256": payload_sha(payload), "category": category,
                "issued_at": now, "expires_at": now + ttl_seconds, "used": False,
            }
            self._save(data)
        return token

    def issue_for_action(self, action, category: str, ttl_seconds: float = 3600,
                         now: float | None = None, config: GateConfig | None = None) -> str:
        """操作・宛先・内容に束縛したトークンを発行する(authorize が要求する形式)。"""
        return self.issue(action_binding(action, config), category, ttl_seconds, now)

    @staticmethod
    def _check_record(rec, payload, category: str, now: float) -> str:
        """空文字なら有効。消費はしない。"""
        if rec is None:
            return "未知のトークン"
        if not isinstance(rec, dict):
            return "承認レコード破損"
        if rec.get("used"):
            return "使用済みトークン(ワンタイム)"
        if now > rec.get("expires_at", 0):
            return "期限切れトークン"
        if rec.get("payload_sha256") != payload_sha(payload):
            return "ペイロードSHA不一致"
        if category and rec.get("category") and rec["category"] != category:
            return "カテゴリ不一致"
        return ""

    def validate(self, token: str, payload, category: str = "",
                 now: float | None = None) -> tuple[bool, str]:
        """束縛・期限・未使用を消費せずに確認する（重複判定・実行可否判定用）。"""
        now = time.time() if now is None else now
        if not token:
            return False, "トークンなし"
        key = sha256_hex(token.encode())
        with open(self.root / ".lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                data = self._load()
            except ValueError:
                return False, "承認ストア破損のため保留"
            why = self._check_record(data.get(key), payload, category, now)
        return (not why), (why or "承認トークン有効(未消費)")

    def consume(self, token: str, payload, category: str = "", now: float | None = None) -> tuple[bool, str]:
        """一致時のみ消費して True。不一致・期限切れ・再利用は消費せず False。"""
        now = time.time() if now is None else now
        if not token:
            return False, "トークンなし"
        key = sha256_hex(token.encode())
        with open(self.root / ".lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                data = self._load()
            except ValueError:
                return False, "承認ストア破損のため保留"
            rec = data.get(key)
            why = self._check_record(rec, payload, category, now)
            if why:
                return False, why
            rec["used"] = True
            rec["used_at"] = now
            data[key] = rec
            self._save(data)
        return True, "承認トークン消費済み"

    def pending_count(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        return sum(1 for r in self._load().values()
                   if isinstance(r, dict) and not r.get("used")
                   and now <= r.get("expires_at", 0))


def authorize(action, store: ApprovalTokenStore | None = None, token: str = "",
              config: GateConfig | None = None, now: float | None = None,
              *, consume: bool = True) -> GateResult:
    """classify + トークン。HOLD のみ、束縛(操作・宛先・データ分類・内容)一致トークンで ALLOW へ。
    ペイロードだけに束縛したトークンは通らない(操作・宛先のすり替え防止)。
    consume=False は実行可否・重複判定のための事前確認で、承認を消費しない。
    実際に新規実行する直前に consume=True で1回だけ確定すること。"""
    result = classify(action, config)
    if result.decision != GATE_HOLD:
        return result  # ALLOW / HARD_DENY はトークンで変えない
    if store is None or not token:
        return result
    check = store.consume if consume else store.validate
    ok, why = check(token, action_binding(action, config), category=result.category,
                    now=now)
    if ok:
        return GateResult(GATE_ALLOW, f"{result.reason} / {why}", result.category)
    return GateResult(GATE_HOLD, f"{result.reason} / トークン拒否: {why}", result.category)
