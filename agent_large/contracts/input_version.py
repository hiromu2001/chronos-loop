"""INIT-00 契約v2: 入力版の統一関数 (レビュー判定 §5-4)。

- 意味のある入力だけを入れ子まで正規化し、キー順・文字コードを固定して
  SHA-256 を生成する。同じ入力には常に同じ入力版を返す。
- 所有者・通知時刻・再試行回数などの実行情報は入力版から分離し、
  ``split_execution_info`` で別途取り出せるようにする。
- 仕様変更は ``spec_hash`` で別管理し、入力版を変えない
  (仕様変更だけで同じ外部操作を再発行しない)。
- 旧版 (v1) 入力ハッシュとの対応表 ``LegacyVersionMap`` を保存できる。
  旧版の入力ハッシュ自体は書き換えない。

Public Core: 個人情報を含まない。標準ライブラリのみ。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
from decimal import Decimal

CONTRACT_VERSION = 2

# 実行情報キー: 入力の意味を変えないため入力版から除外する (入れ子のどこでも)。
# 既存台帳 (harness/ledger.py VOLATILE_KEYS) を継承し、再試行回数系を追加。
EXECUTION_KEYS = frozenset({
    "owner_id", "owner", "assignee", "worker_id",
    "notified_at", "notice_at", "woke_at", "notify_at", "scheduled_notice_at",
    "attempt_no", "retry_no", "retry_count", "attempt_count",
    "tmp_name", "temp_name", "display_text",
})

_INPUT_DOMAIN = "agent-large/input-version/v2\n"
_SPEC_DOMAIN = "agent-large/spec-hash/v2\n"
_LEGACY_DOMAIN = ""  # v1 は素の canonical JSON をそのままハッシュしていた


class InputVersionError(ValueError):
    """正規化できない入力 (非文字列キー・NaN 等)。"""


def _normalize(obj, path="$"):
    """入れ子まで正規化する。実行情報キーは除去する。"""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            raise InputVersionError(f"non-finite float at {path}")
        return 0.0 if obj == 0 else obj  # -0.0 を 0.0 に統一
    if isinstance(obj, Decimal):
        return {"$decimal": format(obj.normalize(), "f")}
    if isinstance(obj, str):
        return obj
    if isinstance(obj, (bytes, bytearray)):
        return {"$bytes_hex": bytes(obj).hex()}
    if isinstance(obj, _dt.datetime):
        if obj.tzinfo is None:
            raise InputVersionError(f"naive datetime at {path}")
        return {"$datetime_utc": obj.astimezone(_dt.timezone.utc).isoformat()}
    if isinstance(obj, _dt.date):
        return {"$date": obj.isoformat()}
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if not isinstance(key, str):
                raise InputVersionError(f"non-string key at {path}: {key!r}")
            if key in EXECUTION_KEYS:
                continue
            out[key] = _normalize(value, f"{path}.{key}")
        return {k: out[k] for k in sorted(out)}
    if isinstance(obj, (list, tuple)):
        return [_normalize(v, f"{path}[{i}]") for i, v in enumerate(obj)]
    if isinstance(obj, (set, frozenset)):
        items = [_normalize(v, f"{path}{{}}") for v in obj]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True,
                                                        ensure_ascii=False))
    raise InputVersionError(f"unsupported type at {path}: {type(obj).__name__}")


def normalize_input(payload):
    """意味のある入力だけを正規化した構造を返す (実行情報は除去)。"""
    return _normalize(payload)


def split_execution_info(payload):
    """(意味入力, 実行情報) に分離する。

    実行情報は ``{"$.a.owner_id": ..., ...}`` のようにパス付きで集める。
    意味入力側は ``normalize_input`` と同じ正規化結果。
    """
    execution = {}

    def walk(obj, path):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if isinstance(key, str) and key in EXECUTION_KEYS:
                    execution[f"{path}.{key}"] = value
                else:
                    walk(value, f"{path}.{key}")
        elif isinstance(obj, (list, tuple)):
            for i, value in enumerate(obj):
                walk(value, f"{path}[{i}]")

    walk(payload, "$")
    return normalize_input(payload), execution


def canonical_bytes(obj) -> bytes:
    """キー順・区切り・文字コード (UTF-8) を固定した canonical JSON。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def input_version(payload) -> str:
    """統一入力版 (SHA-256 hex)。同じ意味入力には常に同じ値を返す。"""
    body = _INPUT_DOMAIN.encode("utf-8") + canonical_bytes(normalize_input(payload))
    return hashlib.sha256(body).hexdigest()


def spec_hash(spec) -> str:
    """仕様版ハッシュ。入力版とは別名前空間で計算し、互いに影響しない。"""
    body = _SPEC_DOMAIN.encode("utf-8") + canonical_bytes(_normalize(spec))
    return hashlib.sha256(body).hexdigest()


def legacy_input_version(payload) -> str:
    """旧版 (v1) の入力ハッシュを再現する。対応表作成用で、新規には使わない。

    v1 は実行情報を除去せず、素の canonical JSON をハッシュしていた。
    """
    def raw(obj):
        if isinstance(obj, dict):
            return {k: raw(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [raw(v) for v in obj]
        return obj
    return hashlib.sha256(canonical_bytes(raw(payload))).hexdigest()


class LegacyVersionMap:
    """旧版入力ハッシュ → 新版入力版 の対応表。旧版の値は書き換えない。"""

    def __init__(self, mapping=None):
        self._map = dict(mapping or {})

    def register(self, payload) -> tuple:
        """同一ペイロードから旧版・新版を計算して対応を記録する。"""
        old, new = legacy_input_version(payload), input_version(payload)
        existing = self._map.get(old)
        if existing is not None and existing != new:
            raise InputVersionError(
                f"legacy hash {old} already mapped to a different input_version")
        self._map[old] = new
        return old, new

    def resolve(self, old_hash):
        """旧版ハッシュに対応する新版入力版。未登録なら None。"""
        return self._map.get(old_hash)

    def to_dict(self):
        return {"contract_version": CONTRACT_VERSION,
                "legacy_to_v2": dict(sorted(self._map.items()))}

    @classmethod
    def from_dict(cls, data):
        if data.get("contract_version") != CONTRACT_VERSION:
            raise InputVersionError("unknown contract_version in legacy map")
        return cls(data.get("legacy_to_v2", {}))

    def __len__(self):
        return len(self._map)
