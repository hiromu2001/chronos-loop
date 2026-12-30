"""OBS-01 Zero-Token Poller: 意味ある差分時のみイベントを発火する差分監視。

平常時（変化なし）はイベント0件＝AI起動0回。初回初期化は無言
（ベースライン確立のみ）。ノイズ（揮発キー・空白ゆらぎ・微小な数値
ゆらぎ・一過性の読み取り失敗）はスクリプト側で弾く。
Public Core: 個人情報を含まない。監視対象は呼び出し側が注入する。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from ..contracts.types import Event, canonical, sha256_hex

# 既定で無視する揮発キー（タイムスタンプ・カウンタ類）
DEFAULT_VOLATILE_KEYS = frozenset({
    "ts", "timestamp", "updated_at", "checked_at", "fetched_at",
    "request_id", "trace_id", "etag", "view_count", "views",
})


@dataclass
class WatchTarget:
    """監視対象1件。path（ファイルSHA）か value_fn（値）のどちらか。"""
    name: str
    path: Optional[str] = None
    value_fn: Optional[Callable[[], Any]] = None
    domain: str = ""
    urgency: str = "normal"
    ignore_keys: frozenset = frozenset()      # 値の中の無視キー（追加分）
    ignore_patterns: tuple = ()               # テキスト行の無視正規表現
    float_tolerance: float = 0.0              # これ以下の数値変化はノイズ
    confirm_polls: int = 1                    # 変化が何回連続したら発火するか
    error_threshold: int = 3                  # 読み取り失敗が何回連続したら発火するか
    # AST-04: 値が変わらなくても失効を検出する、差分とは独立の時間イベント。
    # 値が一度も変わらない誤記録（固定化した誤り）を差分監視だけでは見つけられない。
    max_age_seconds: Optional[float] = None   # 最終実測からこの秒数を超えたら stale_observation
    observed_at_fn: Optional[Callable[[], Optional[float]]] = None
    # 最終実測の日時 (epoch)。未指定: path は更新時刻、value_fn は最後に値が
    # 変わった（確認された）時刻。
    expires_at_fn: Optional[Callable[[], Optional[float]]] = None
    # 証拠・観測の有効期限 (epoch)。到来で evidence_expired
    recheck_at_fn: Optional[Callable[[], Optional[float]]] = None
    # 再確認期限 (epoch)。到来で recheck_due。期限が更新されたら再び発火できる

    def __post_init__(self):
        if (self.path is None) == (self.value_fn is None):
            raise ValueError(f"{self.name}: path と value_fn はどちらか一方だけ指定する")
        if self.confirm_polls < 1 or self.error_threshold < 1:
            raise ValueError(f"{self.name}: confirm_polls/error_threshold は1以上")
        if self.max_age_seconds is not None and not (
                isinstance(self.max_age_seconds, (int, float))
                and not isinstance(self.max_age_seconds, bool)
                and self.max_age_seconds > 0):
            raise ValueError(f"{self.name}: max_age_seconds は正の数")


def _strip_noise(value: Any, ignore_keys: frozenset, tolerance: float) -> Any:
    """揮発キーを落とし、許容誤差内の数値を丸めて正規化する。"""
    if isinstance(value, dict):
        return {k: _strip_noise(v, ignore_keys, tolerance)
                for k, v in sorted(value.items()) if k not in ignore_keys}
    if isinstance(value, (list, tuple)):
        return [_strip_noise(v, ignore_keys, tolerance) for v in value]
    if isinstance(value, float) and tolerance > 0:
        # 許容誤差の格子に丸める（誤差未満のゆらぎは同一視）
        return round(value / tolerance) * tolerance
    if isinstance(value, str):
        return " ".join(value.split())  # 空白ゆらぎを吸収
    return value


def _digest_of(target: WatchTarget) -> tuple[Optional[str], Optional[int]]:
    """(digest, size)。ファイル不在は (None, None)。例外は呼び出し側へ。"""
    if target.path is not None:
        p = Path(target.path)
        if not p.exists():
            return None, None
        data = p.read_bytes()
        if target.ignore_patterns:
            text = data.decode("utf-8", errors="replace")
            pats = [re.compile(pat) for pat in target.ignore_patterns]
            kept = [ln for ln in text.splitlines()
                    if not any(pat.search(ln) for pat in pats)]
            data = "\n".join(kept).encode()
        return sha256_hex(data), len(data)
    value = target.value_fn()
    keys = DEFAULT_VOLATILE_KEYS | target.ignore_keys
    norm = _strip_noise(value, keys, target.float_tolerance)
    blob = canonical(norm)
    return sha256_hex(blob), len(blob)


@dataclass
class _TargetState:
    digest: Optional[str] = None
    initialized: bool = False
    pending_digest: Optional[str] = None
    pending_count: int = 0
    error_count: int = 0
    error_reported: bool = False
    # AST-04: 時間イベントの状態 (旧状態ファイルには無いので既定値で読める)
    last_change_ts: Optional[float] = None    # 値の最終変化・確認時刻
    stale_reported: bool = False
    expiry_reported_for: Optional[float] = None
    recheck_reported_for: Optional[float] = None


class Poller:
    """差分監視の核。状態はJSONファイルへ原子的に永続化できる。

    poll() は変化があった対象についてだけ Event を返す。
    初回（対象ごとに未初期化）はベースラインを記録するだけで無言。
    """

    def __init__(self, state_path: Optional[str] = None,
                 clock: Callable[[], float] = time.time):
        self.state_path = Path(state_path) if state_path else None
        self.clock = clock
        self.targets: dict[str, WatchTarget] = {}
        self._state: dict[str, _TargetState] = {}
        self.state_recovered = False  # 状態ファイル破損から再初期化したか
        self._load()

    # -- 状態永続化 ------------------------------------------------------
    def _load(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            for name, s in raw.get("targets", {}).items():
                self._state[name] = _TargetState(**s)
        except (ValueError, TypeError, OSError):
            # 破損状態で誤発火させない: 全対象を未初期化（無言再初期化）へ
            self._state = {}
            self.state_recovered = True

    def _save(self) -> None:
        if not self.state_path:
            return
        payload = {"version": 1, "targets": {
            name: vars(s) for name, s in self._state.items()}}
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.state_path.parent),
                                   prefix=".poller-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, self.state_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # -- 登録 ------------------------------------------------------------
    def add(self, target: WatchTarget) -> None:
        if target.name in self.targets:
            raise ValueError(f"監視対象が重複: {target.name}")
        self.targets[target.name] = target
        self._state.setdefault(target.name, _TargetState())

    def remove(self, name: str) -> None:
        self.targets.pop(name, None)
        self._state.pop(name, None)
        self._save()

    # -- 本体 ------------------------------------------------------------
    def poll(self) -> list[Event]:
        events: list[Event] = []
        for target in self.targets.values():
            ev = self._poll_one(target)
            if ev is not None:
                events.append(ev)
            # 差分の有無と独立に、実測の経過・証拠の失効・再確認期限を見る (AST-04)
            events.extend(self._poll_timers(target))
        self._save()
        return events

    def _call_time(self, fn: Optional[Callable[[], Optional[float]]]
                   ) -> Optional[float]:
        if fn is None:
            return None
        try:
            value = fn()
        except Exception:
            return None
        if value is None or isinstance(value, bool) \
                or not isinstance(value, (int, float)):
            return None
        return float(value)

    def _last_observed(self, target: WatchTarget, st: _TargetState
                       ) -> Optional[float]:
        explicit = self._call_time(target.observed_at_fn)
        if explicit is not None:
            return explicit
        if target.path is not None:
            try:
                return Path(target.path).stat().st_mtime
            except OSError:
                return None
        return st.last_change_ts

    def _poll_timers(self, target: WatchTarget) -> list[Event]:
        st = self._state[target.name]
        now = float(self.clock())
        events: list[Event] = []

        if target.max_age_seconds is not None:
            seen = self._last_observed(target, st)
            if seen is None:
                age = None
            else:
                age = now - seen
            if age is not None and age > target.max_age_seconds:
                if not st.stale_reported:
                    st.stale_reported = True
                    events.append(self._event(
                        target, "stale_observation",
                        {"age_seconds": age,
                         "max_age_seconds": float(target.max_age_seconds),
                         "last_observed_at": seen}))
            else:
                st.stale_reported = False  # 実測が更新された。再び失効したら再発火

        expires = self._call_time(target.expires_at_fn)
        if expires is not None and now >= expires \
                and st.expiry_reported_for != expires:
            st.expiry_reported_for = expires
            events.append(self._event(
                target, "evidence_expired",
                {"expires_at": expires, "expired_for_seconds": now - expires}))

        recheck = self._call_time(target.recheck_at_fn)
        if recheck is not None and now >= recheck \
                and st.recheck_reported_for != recheck:
            st.recheck_reported_for = recheck
            events.append(self._event(
                target, "recheck_due",
                {"recheck_at": recheck, "overdue_seconds": now - recheck}))
        return events

    def _poll_one(self, target: WatchTarget) -> Optional[Event]:
        st = self._state[target.name]
        try:
            digest, size = _digest_of(target)
        except Exception as exc:  # 一過性失敗はノイズとして数えるだけ
            st.error_count += 1
            if (st.initialized and st.error_count >= target.error_threshold
                    and not st.error_reported):
                st.error_reported = True
                return self._event(target, "poll_error",
                                   {"error": f"{type(exc).__name__}: {exc}",
                                    "consecutive_errors": st.error_count})
            return None
        st.error_count = 0
        st.error_reported = False

        if not st.initialized:
            st.digest, st.initialized = digest, True  # 初回は無言
            st.last_change_ts = float(self.clock())
            return None
        if digest == st.digest:
            st.pending_digest, st.pending_count = None, 0
            return None

        # 変化候補: confirm_polls 回連続で同じ新digestを見たら発火
        if digest == st.pending_digest:
            st.pending_count += 1
        else:
            st.pending_digest, st.pending_count = digest, 1
        if st.pending_count < target.confirm_polls:
            return None

        old = st.digest
        st.digest = digest
        st.last_change_ts = float(self.clock())
        st.pending_digest, st.pending_count = None, 0
        if old is None and digest is not None:
            kind = "appeared"
        elif old is not None and digest is None:
            kind = "disappeared"
        else:
            kind = "changed"
        return self._event(target, kind,
                           {"old_digest": old, "new_digest": digest,
                            "size": size})

    def _event(self, target: WatchTarget, kind: str, payload: dict) -> Event:
        return Event(component="OBS-01", type=kind, ts=self.clock(),
                     payload={"target": target.name, "domain": target.domain,
                              "urgency": target.urgency,
                              "delta_digest": payload.get("new_digest"),
                              **payload})

    def baseline_digest(self, name: str) -> Optional[str]:
        st = self._state.get(name)
        return st.digest if st and st.initialized else None
