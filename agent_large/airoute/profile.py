"""ユーザー別モデル選択プロファイル (Chronos Loop 追加設計 §3-§4)。

保存形式・厳格検証・ユーザー別保存・実行計画への変換を担う。
認証情報・任意シェル・実行ファイルパス・接続先 URL は設定内に持たせない。
未接続・課金区分不明でも保存はできるが、実行計画からは除外する。
"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

try:  # 既存 config の思考量列挙を正本とする
    from .config import EFFORTS
except Exception:  # pragma: no cover - 単体読み込み時のフォールバック
    EFFORTS = ("low", "medium", "high", "xhigh", "max")

CORE_ROLES = ("design", "implementation", "review")
EXTRA_ROLES = ("requirements", "research", "tests", "debug",
               "second_review", "final_qa", "routine")
ALL_ROLES = CORE_ROLES + EXTRA_ROLES
MUSE_TARGET = "@muse"

PREFERENCES = ("quality", "balanced", "speed", "economy", "custom")
BILLING_VALUES = ("subscription_only", "metered", "unknown")
ON_UNAVAILABLE_VALUES = ("ask", "wait", "fallback", "muse")
ROLE_MODES = ("manual", "muse_recommended")
SCHEMA_VERSION = 1

__all__ = [
    "apply_role_override", "effective_job_profile",
    "CORE_ROLES", "EXTRA_ROLES", "ALL_ROLES", "MUSE_TARGET",
    "PREFERENCES", "BILLING_VALUES", "ON_UNAVAILABLE_VALUES", "ROLE_MODES",
    "EFFORTS", "SCHEMA_VERSION",
    "ProfileError", "RevisionConflict",
    "validate_profile", "ProfileStore", "muse_enabled",
    "to_routing_policy_dict", "execution_plan", "same_model",
]


class ProfileError(ValueError):
    """プロファイルが不正、または保存データが破損・未対応。"""


class RevisionConflict(ProfileError):
    """expected_revision が保存済み revision と一致しない。"""


# ---------------------------------------------------------------------------
# 文字列の安全検査
# ---------------------------------------------------------------------------

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_CREDENTIAL_KEY_RE = re.compile(
    r"(^|[_-])(token|secret|password|passwd|api[_-]?key|apikey|credential|"
    r"credentials|private[_-]?key|access[_-]?key|auth|cookie|session|"
    r"bearer|authorization)($|[_-])|apiKey|accessToken|refreshToken|clientSecret",
    re.IGNORECASE)
_URL_RE = re.compile(r"(://|^(?:https?|ftp|file|ssh|git):)", re.IGNORECASE)
_PATH_RE = re.compile(
    r"(^~[/\\]|^/|^\\\\|^[A-Za-z]:[\\/]|(?:^|[\s\"'(])\.\.?[/\\]|"
    r"(?:^|[\s\"'(])/(?:home|Users|etc|var|tmp|root|usr|opt|private)/)")
_SHELL_RE = re.compile(r"(\$\(|`|\|\||&&|;\s*\S|\|\s*\S|>\s*\S|<\s*\S|\n|\r)")
_TOKEN_VALUE_RE = re.compile(
    r"(-----BEGIN|Bearer\s+\S+|sk-[A-Za-z0-9_-]{8,}|"
    r"gh[pousr]_[A-Za-z0-9]{8,}|AKIA[0-9A-Z]{12,})")


def _check_safe_string(value: str, where: str) -> None:
    if _URL_RE.search(value):
        raise ProfileError(f"{where}: URL は保存できない")
    if _PATH_RE.search(value):
        raise ProfileError(f"{where}: パスは保存できない")
    if "$(" in value or "`" in value or "\n" in value or "\r" in value:
        raise ProfileError(f"{where}: シェル文字列は保存できない")
    if _TOKEN_VALUE_RE.search(value):
        raise ProfileError(f"{where}: 認証情報らしき値は保存できない")


def _check_identifier(value, where: str, *, allow_slash_colon: bool = False) -> str:
    """ID / アダプター / モデル名など、実行系に渡る識別子の検査。"""
    if not isinstance(value, str) or not value:
        raise ProfileError(f"{where}: 空でない文字列であること")
    if value == MUSE_TARGET:
        raise ProfileError(f"{where}: {MUSE_TARGET} は予約値")
    _check_safe_string(value, where)
    if allow_slash_colon:
        # モデル名は "provider/model:tag" 形式があり得る。ただし
        # 先頭スラッシュ・".."・空白・シェル記号は拒否する。
        if (value.startswith(("/", ".", "~")) or ".." in value
                or any(c in value for c in " \t;|&<>\"'\\$`")
                or _SHELL_RE.search(value)):
            raise ProfileError(f"{where}: 不正な識別子 {value!r}")
    else:
        if not _ID_RE.match(value) or ".." in value:
            raise ProfileError(f"{where}: 不正な識別子 {value!r}")
    if len(value) > 200:
        raise ProfileError(f"{where}: 長すぎる")
    return value


def _check_free_text(value, where: str) -> str:
    if not isinstance(value, str):
        raise ProfileError(f"{where}: 文字列であること")
    if len(value) > 10000:
        raise ProfileError(f"{where}: 長すぎる")
    _check_safe_string(value, where)
    return value


def _scan_credential_keys(obj, where: str = "") -> None:
    if isinstance(obj, dict):
        for key, val in obj.items():
            if not isinstance(key, str):
                raise ProfileError(f"{where or 'profile'}: キーは文字列であること")
            if _CREDENTIAL_KEY_RE.search(key):
                raise ProfileError(f"{where}{key}: 認証情報らしきキーは保存できない")
            _scan_credential_keys(val, f"{where}{key}.")
    elif isinstance(obj, list):
        for i, val in enumerate(obj):
            _scan_credential_keys(val, f"{where}[{i}].")


def _reject_unknown(raw: dict, allowed: set, where: str) -> None:
    unknown = set(raw) - allowed
    if unknown:
        raise ProfileError(f"{where}: 未知フィールド {sorted(unknown)}")


def _require_bool(value, where: str) -> bool:
    if not isinstance(value, bool):
        raise ProfileError(f"{where}: 真偽値であること")
    return value


def _optional_bool(raw: dict, name: str, default: bool, where: str) -> bool:
    if name not in raw or raw[name] is None and name not in raw:
        return default
    return _require_bool(raw[name], f"{where}.{name}")


# ---------------------------------------------------------------------------
# 検証・正規化
# ---------------------------------------------------------------------------

_TOP_FIELDS = {"schema_version", "revision", "preference", "allow_metered",
               "require_distinct_reviewer", "connections", "candidates",
               "roles", "custom_order", "muse_only", "muse", "memo", "notes"}
_CONNECTION_FIELDS = {"adapter", "billing", "label", "display_name",
                      "enabled", "origin", "memo", "notes"}
_MUSE_FIELDS = {"enabled", "identity"}
CONNECTION_ORIGINS = ("manual", "detected")
_CANDIDATE_FIELDS = {"connection", "model", "aliases", "label",
                     "display_name", "enabled", "memo", "notes"}
_ROLE_FIELDS = {"mode", "target", "effort", "reason", "on_unavailable",
                "alternatives", "enabled", "memo", "notes"}
_ALTERNATIVE_FIELDS = {"target", "effort", "reason"}


def _validate_effort(value, where: str):
    if value is None:
        return None
    if not isinstance(value, str) or value not in EFFORTS:
        raise ProfileError(f"{where}: 未知の思考量 {value!r} (許容 {EFFORTS} または null)")
    return value


def _validate_target(value, candidates: dict, where: str):
    if value is None:
        return None
    if value == MUSE_TARGET:
        return value
    _check_identifier(value, where)
    if value not in candidates:
        raise ProfileError(f"{where}: 参照先候補が未定義 {value!r}")
    return value


def _validate_alternatives(raw_alts, candidates: dict, primary, where: str) -> list:
    if raw_alts is None:
        return []
    if not isinstance(raw_alts, list):
        raise ProfileError(f"{where}: リストであること")
    out, seen = [], set()
    for i, alt in enumerate(raw_alts):
        aw = f"{where}[{i}]"
        if not isinstance(alt, dict):
            raise ProfileError(f"{aw}: 辞書であること")
        _reject_unknown(alt, _ALTERNATIVE_FIELDS, aw)
        if "target" not in alt:
            raise ProfileError(f"{aw}.target: 必須")
        target = _validate_target(alt["target"], candidates, f"{aw}.target")
        if target is None:
            raise ProfileError(f"{aw}.target: null 不可")
        if target == primary:
            raise ProfileError(f"{aw}.target: 主担当と同じ代替先は不可")
        if target in seen:
            raise ProfileError(f"{where}: 代替先が重複 {target!r}")
        seen.add(target)
        entry = {"target": target,
                 "effort": _validate_effort(alt.get("effort"), f"{aw}.effort")}
        if "reason" in alt and alt["reason"] is not None:
            entry["reason"] = _check_free_text(alt["reason"], f"{aw}.reason")
        out.append(entry)
    return out


def _validate_custom_order(raw_order, candidates: dict):
    if raw_order is None:
        return None

    def check_list(values, where):
        if not isinstance(values, list):
            raise ProfileError(f"{where}: リストであること")
        out, seen = [], set()
        for v in values:
            target = _validate_target(v, candidates, where)
            if target is None:
                raise ProfileError(f"{where}: null 不可")
            if target in seen:
                raise ProfileError(f"{where}: 重複 {target!r}")
            seen.add(target)
            out.append(target)
        return out

    if isinstance(raw_order, list):
        return check_list(raw_order, "custom_order")
    if isinstance(raw_order, dict):
        out = {}
        for role, values in raw_order.items():
            if role not in ALL_ROLES:
                raise ProfileError(f"custom_order: 未知の工程 {role!r}")
            out[role] = check_list(values, f"custom_order.{role}")
        return out
    raise ProfileError("custom_order: リストまたは工程別辞書であること")


def validate_profile(data, *, allow_incomplete: bool = False) -> dict:
    """プロファイルを厳格に検証し、正規化したコピーを返す。

    - 未知フィールド・型・列挙値・参照先・予約値・代替先を厳格に見る
      (重複キーは JSON 読込側で検出する)。
    - billing / preference / effort は null 可。on_unavailable は
      ask / wait / fallback / muse。fallback 時は alternatives 必須。
    - 認証情報らしきキー・URL・パス・シェル文字列は拒否する。
    - allow_metered=False でも metered 接続の保存は可 (実行計画で除外)。
      billing=unknown も保存可 (実行保留)。
    - allow_incomplete=False では必須3工程の割当が必須。True (下書き)
      では未割当を許す。preference=custom では custom_order 必須。
    """
    if not isinstance(data, dict):
        raise ProfileError("profile: 辞書であること")
    _scan_credential_keys(data)
    _reject_unknown(data, _TOP_FIELDS, "profile")

    schema_version = data.get("schema_version", SCHEMA_VERSION)
    if isinstance(schema_version, bool) or not isinstance(schema_version, int):
        raise ProfileError("schema_version: 整数であること")
    if schema_version != SCHEMA_VERSION:
        raise ProfileError(f"schema_version: 未対応バージョン {schema_version!r}")

    revision = data.get("revision", 0)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ProfileError("revision: 0以上の整数であること")

    preference = data.get("preference")
    if preference is not None and preference not in PREFERENCES:
        raise ProfileError(f"preference: 未知 {preference!r} (許容 {PREFERENCES} または null)")

    allow_metered = _optional_bool(data, "allow_metered", False, "profile")
    require_distinct = _optional_bool(
        data, "require_distinct_reviewer", False, "profile")
    muse_only = _optional_bool(data, "muse_only", False, "profile")

    # --- muse (ホスト自身を一級候補として扱う。identity は任意) ---
    raw_muse = data.get("muse") or {}
    if not isinstance(raw_muse, dict):
        raise ProfileError("muse: 辞書であること")
    _reject_unknown(raw_muse, _MUSE_FIELDS, "muse")
    muse_identity = raw_muse.get("identity")
    if muse_identity is not None:
        muse_identity = _check_identifier(
            muse_identity, "muse.identity", allow_slash_colon=True)
    muse_block = {
        # muse_only=true なら muse.enabled=true に揃える
        "enabled": muse_only or _optional_bool(raw_muse, "enabled", False, "muse"),
        "identity": muse_identity,
    }

    # --- connections ---
    raw_connections = data.get("connections") or {}
    if not isinstance(raw_connections, dict):
        raise ProfileError("connections: 辞書であること")
    connections: dict = {}
    for conn_id, raw in raw_connections.items():
        where = f"connections.{conn_id}"
        _check_identifier(conn_id, "connections のキー")
        if not isinstance(raw, dict):
            raise ProfileError(f"{where}: 辞書であること")
        _reject_unknown(raw, _CONNECTION_FIELDS, where)
        if "adapter" not in raw:
            raise ProfileError(f"{where}.adapter: 必須")
        adapter = _check_identifier(raw["adapter"], f"{where}.adapter")
        billing = raw.get("billing")
        if billing is not None and billing not in BILLING_VALUES:
            raise ProfileError(
                f"{where}.billing: 未知 {billing!r} (許容 {BILLING_VALUES} または null)")
        origin = raw.get("origin") or "manual"
        if origin not in CONNECTION_ORIGINS:
            raise ProfileError(
                f"{where}.origin: 未知 {origin!r} (許容 {CONNECTION_ORIGINS})")
        entry = {"adapter": adapter, "billing": billing, "origin": origin,
                 "enabled": _optional_bool(raw, "enabled", True, where)}
        for name in ("label", "display_name", "memo", "notes"):
            if name in raw and raw[name] is not None:
                entry[name] = _check_free_text(raw[name], f"{where}.{name}")
        connections[conn_id] = entry

    # --- candidates ---
    raw_candidates = data.get("candidates") or {}
    if not isinstance(raw_candidates, dict):
        raise ProfileError("candidates: 辞書であること")
    candidates: dict = {}
    for cand_id, raw in raw_candidates.items():
        where = f"candidates.{cand_id}"
        _check_identifier(cand_id, "candidates のキー")
        if not isinstance(raw, dict):
            raise ProfileError(f"{where}: 辞書であること")
        _reject_unknown(raw, _CANDIDATE_FIELDS, where)
        if "connection" not in raw:
            raise ProfileError(f"{where}.connection: 必須")
        connection = _check_identifier(raw["connection"], f"{where}.connection")
        if connection not in connections:
            raise ProfileError(f"{where}.connection: 参照先接続が未定義 {connection!r}")
        if "model" not in raw:
            raise ProfileError(f"{where}.model: 必須")
        model = _check_identifier(raw["model"], f"{where}.model",
                                  allow_slash_colon=True)
        aliases_raw = raw.get("aliases") or []
        if not isinstance(aliases_raw, list):
            raise ProfileError(f"{where}.aliases: リストであること")
        aliases = []
        for alias in aliases_raw:
            alias = _check_identifier(alias, f"{where}.aliases",
                                      allow_slash_colon=True)
            if alias not in aliases and alias != model:
                aliases.append(alias)
        entry = {"connection": connection, "model": model, "aliases": aliases,
                 "enabled": _optional_bool(raw, "enabled", True, where)}
        for name in ("label", "display_name", "memo", "notes"):
            if name in raw and raw[name] is not None:
                entry[name] = _check_free_text(raw[name], f"{where}.{name}")
        candidates[cand_id] = entry

    # --- custom_order ---
    custom_order = _validate_custom_order(data.get("custom_order"), candidates)
    if preference == "custom":
        if not custom_order or (isinstance(custom_order, dict)
                                and not any(custom_order.values())):
            raise ProfileError("preference=custom では custom_order が必須")

    # --- roles ---
    raw_roles = data.get("roles") or {}
    if not isinstance(raw_roles, dict):
        raise ProfileError("roles: 辞書であること")
    for role in raw_roles:
        if role not in ALL_ROLES:
            raise ProfileError(f"roles: 未知の工程 {role!r}")
    roles: dict = {}
    for role in ALL_ROLES:  # 正規順 (候補順は candidates 側で保持)
        if role not in raw_roles:
            continue
        raw = raw_roles[role]
        where = f"roles.{role}"
        if raw is None:  # 下書きの未割当
            if not allow_incomplete and role in CORE_ROLES:
                raise ProfileError(f"{where}: 必須工程が未割当")
            roles[role] = {"mode": "manual", "target": None, "effort": None,
                           "on_unavailable": "ask", "alternatives": [],
                           "enabled": role in CORE_ROLES}
            continue
        if not isinstance(raw, dict):
            raise ProfileError(f"{where}: 辞書であること")
        _reject_unknown(raw, _ROLE_FIELDS, where)
        target = _validate_target(raw.get("target"), candidates, f"{where}.target")
        mode = raw.get("mode")
        if mode is None:
            if target is not None and not allow_incomplete:
                raise ProfileError(f"{where}.mode: 必須")
            mode = "manual"
        elif mode not in ROLE_MODES:
            raise ProfileError(f"{where}.mode: 未知 {mode!r} (許容 {ROLE_MODES})")
        effort = _validate_effort(raw.get("effort"), f"{where}.effort")
        on_unavailable = raw.get("on_unavailable", "ask")
        if on_unavailable not in ON_UNAVAILABLE_VALUES:
            raise ProfileError(
                f"{where}.on_unavailable: 未知 {on_unavailable!r} "
                f"(許容 {ON_UNAVAILABLE_VALUES})")
        alternatives = _validate_alternatives(
            raw.get("alternatives"), candidates, target, f"{where}.alternatives")
        if on_unavailable == "fallback" and not alternatives:
            raise ProfileError(f"{where}: on_unavailable=fallback では alternatives が必須")
        if on_unavailable != "fallback" and alternatives:
            raise ProfileError(
                f"{where}: alternatives は on_unavailable=fallback のときだけ指定できる")
        enabled = _optional_bool(raw, "enabled", True, where)
        if not allow_incomplete:
            if role in CORE_ROLES:
                if target is None:
                    raise ProfileError(f"{where}: 必須工程が未割当")
                if not enabled:
                    raise ProfileError(f"{where}: 必須工程は無効化できない")
            elif enabled and target is None:
                raise ProfileError(f"{where}: 有効な追加工程が未割当")
        entry = {"mode": mode, "target": target, "effort": effort,
                 "on_unavailable": on_unavailable,
                 "alternatives": alternatives, "enabled": enabled}
        if "reason" in raw and raw["reason"] is not None:
            entry["reason"] = _check_free_text(raw["reason"], f"{where}.reason")
        for name in ("memo", "notes"):
            if name in raw and raw[name] is not None:
                entry[name] = _check_free_text(raw[name], f"{where}.{name}")
        roles[role] = entry

    if not allow_incomplete:
        for role in CORE_ROLES:
            if role not in roles or roles[role]["target"] is None:
                raise ProfileError(f"roles.{role}: 必須工程が未割当")

    out = {
        "schema_version": schema_version,
        "revision": revision,
        "preference": preference,
        "allow_metered": allow_metered,
        "require_distinct_reviewer": require_distinct,
        "muse_only": muse_only,
        "muse": muse_block,
        "connections": connections,
        "candidates": candidates,
        "roles": roles,
    }
    if custom_order is not None:
        out["custom_order"] = custom_order
    for name in ("memo", "notes"):
        if name in data and data[name] is not None:
            out[name] = _check_free_text(data[name], name)

    if require_distinct and not allow_incomplete:
        impl = roles.get("implementation", {}).get("target")
        review = roles.get("review", {}).get("target")
        if impl and review and same_model(out, impl, review) is True:
            raise ProfileError(
                "require_distinct_reviewer: レビューと実装が同一モデル")
    return out


def muse_enabled(profile) -> bool:
    """Muse が候補として有効か (muse_only または muse.enabled)。"""
    if not isinstance(profile, dict):
        return False
    if profile.get("muse_only"):
        return True
    muse = profile.get("muse")
    return bool(isinstance(muse, dict) and muse.get("enabled"))


# ---------------------------------------------------------------------------
# 同一モデル判定
# ---------------------------------------------------------------------------

def same_model(profile, cand_a, cand_b):
    """2候補が同一モデルか。True / False / 不明なら None。

    同一 connection+model、または aliases の一致で True。@muse 同士は True。
    @muse と外部候補は muse.identity が未設定なら不明 (None)、設定済みなら
    相手の model / aliases との一致で判定する。
    候補がプロファイルに無い・モデル名が同じでも接続が違う場合は不明 (None)。
    """
    if cand_a is None or cand_b is None:
        return None
    if cand_a == MUSE_TARGET and cand_b == MUSE_TARGET:
        return True
    if cand_a == MUSE_TARGET or cand_b == MUSE_TARGET:
        # Muse の実体モデル (identity) が未設定なら同一性は不明。
        # 設定済みなら相手候補の model / aliases と一致するかで判定する。
        identity = ((profile or {}).get("muse") or {}).get("identity") \
            if isinstance((profile or {}).get("muse"), dict) else None
        if not identity:
            return None
        other = cand_b if cand_a == MUSE_TARGET else cand_a
        cand = ((profile or {}).get("candidates") or {}).get(other)
        if not isinstance(cand, dict) or not cand.get("model"):
            return None
        names = {cand["model"], *(cand.get("aliases") or [])}
        return identity in names
    if cand_a == cand_b:
        return True
    candidates = (profile or {}).get("candidates") or {}
    a, b = candidates.get(cand_a), candidates.get(cand_b)
    if not isinstance(a, dict) or not isinstance(b, dict):
        return None
    model_a, model_b = a.get("model"), b.get("model")
    if not model_a or not model_b:
        return None
    if a.get("connection") == b.get("connection") and model_a == model_b:
        return True
    names_a = {model_a, cand_a, *(a.get("aliases") or [])}
    names_b = {model_b, cand_b, *(b.get("aliases") or [])}
    # 別名が相手のモデル名・別名と一致すれば同一モデルとみなす
    if (set(a.get("aliases") or []) & names_b) or \
            (set(b.get("aliases") or []) & names_a):
        return True
    if model_a == model_b:
        # 同名でも接続が違えば同一実体かは分からない
        return None
    return False


# ---------------------------------------------------------------------------
# 実行計画への変換
# ---------------------------------------------------------------------------

def _candidate_block_reason(profile: dict, cand_id: str):
    """候補が実行不可なら理由コード、実行可なら None。"""
    cand = profile["candidates"].get(cand_id)
    if cand is None:
        return "unknown_candidate"
    if not cand.get("enabled", True):
        return "disabled"
    conn = profile["connections"].get(cand["connection"])
    if conn is None:
        return "unknown_connection"
    if not conn.get("enabled", True):
        return "disabled"
    billing = conn.get("billing")
    if billing == "subscription_only":
        return None
    if billing == "metered":
        return None if profile.get("allow_metered") else "billing_metered_not_allowed"
    return "billing_unknown"  # unknown / null は実行保留


def apply_role_override(cfg: dict, override) -> dict:
    """今回限りの担当変更を工程設定へ適用した新しい設定を返す (T20〜T21)。

    計画 (execution_plan) と実行 (StageWorkflow.run_stage) が同じ関数で
    ジョブの有効設定を作る。担当の差し替え (文字列) か、target / effort 等の
    上書き (辞書) だけを受け付け、enabled は上書きしない。"""
    out = copy.deepcopy(cfg) if isinstance(cfg, dict) else {}
    if isinstance(override, str):
        out["target"] = override
    elif isinstance(override, dict):
        out.update({k: v for k, v in copy.deepcopy(override).items()
                    if k != "enabled"})
    return out


def effective_job_profile(profile: dict, pending: dict | None,
                          job_id) -> tuple[dict, str | None]:
    """ジョブの有効な設定と実装の実担当 (あれば) を返す。

    保存済みのジョブ別 override を設定へ反映する。計画も実行も同じ入力を
    この関数へ渡すことで、独立レビュー判定が食い違わない。"""
    base = copy.deepcopy(profile)
    pending = pending if isinstance(pending, dict) else {}
    overrides = (pending.get("job_overrides") or {}).get(str(job_id)) or {}
    roles = base.get("roles")
    if isinstance(roles, dict) and isinstance(overrides, dict):
        for role, override in overrides.items():
            if role in roles:
                roles[role] = apply_role_override(roles[role], override)
    actual = (pending.get("actuals") or {}).get(str(job_id))
    return base, (str(actual) if actual else None)


def execution_plan(profile, ready=None, *, ready_candidates=None,
                   actual_implementation: str | None = None) -> dict:
    """設定から実行計画を作る。

    ready (候補ID集合) を指定すると、その候補だけを実行可能とみなす。
    billing=unknown・未許可 metered・無効化・未準備の候補は unavailable に
    入り、policy_dict の経路には含まれない。effort=null はそのまま保持し、
    effort_specified=False で「指定なし」を保持する。
    """
    prof = validate_profile(profile, allow_incomplete=True)
    ready_set = None
    ready_arg = ready_candidates if ready_candidates is not None else ready
    if ready_arg is not None:
        ready_set = {str(r) for r in ready_arg}

    roles_out: dict = {}
    muse_roles: list = []
    unavailable: list = []
    models: dict = {}
    task_routes: dict = {}

    impl_target = actual_implementation if actual_implementation is not None \
        else (prof["roles"].get("implementation") or {}).get("target")

    for role in ALL_ROLES:
        entry = prof["roles"].get(role)
        if entry is None:
            if role in CORE_ROLES:
                unavailable.append({"role": role, "target": None,
                                    "reason": "unassigned"})
            continue
        if role in EXTRA_ROLES and not entry.get("enabled", True):
            continue
        target = entry.get("target")
        effort = entry.get("effort")
        roles_out[role] = {
            "target": target,
            "executor_kind": ("host" if target == MUSE_TARGET
                              else "external" if target else None),
            # Muse の思考量は指定なし (null) をそのまま保持する
            # (ホストの思考量はこの仕組みから操作できないため)。
            "effort": effort,
            "effort_specified": effort is not None,
            "mode": entry.get("mode", "manual"),
            "on_unavailable": entry.get("on_unavailable", "ask"),
            "alternatives": copy.deepcopy(entry.get("alternatives") or []),
        }
        if target is None:
            unavailable.append({"role": role, "target": None,
                                "reason": "unassigned"})
            continue
        # 独立レビュー必須時は Muse であっても同一性判定を省略しない (T20〜T21)。
        # 計画と実行で同じ判定・同じ理由コードを返す。
        distinct_reason = None
        if prof.get("require_distinct_reviewer") and role == "review" \
                and impl_target and (target == MUSE_TARGET or entry.get("enabled", True)):
            same = same_model(prof, impl_target, target)
            if same is True:
                distinct_reason = "reviewer_not_distinct"
            elif same is None:
                distinct_reason = "reviewer_identity_unknown"
        if target == MUSE_TARGET:
            if distinct_reason is not None:
                unavailable.append({"role": role, "target": target,
                                    "reason": distinct_reason})
            else:
                muse_roles.append(role)
            continue
        reason = None
        if not entry.get("enabled", True):
            reason = "disabled"
        elif distinct_reason is not None:
            reason = distinct_reason
        if reason is None:
            reason = _candidate_block_reason(prof, target)
        if reason is None and ready_set is not None and target not in ready_set:
            reason = "not_ready"
        if reason is not None:
            unavailable.append({"role": role, "target": target, "reason": reason})
            continue
        cand = prof["candidates"][target]
        conn = prof["connections"][cand["connection"]]
        key = f"{target}_{effort if effort is not None else 'none'}"
        models.setdefault(key, {
            "cli": conn["adapter"],
            "model": cand["model"],
            # 思考量が未指定 (None) なら medium に変換せず、そのまま渡す
            "effort": effort,
            # 実際の共有契約 (接続) の単位で利用枠を合算する。思考量や
            # 名義が違っても同じ契約なら同じ枠を消費する。
            "quota_group": cand["connection"],
        })
        task_routes[role] = {"chain": [key]}

    policy_dict = None
    if models and task_routes:
        policy_dict = {
            "version": 2,
            "global_mode": "balanced",
            "judge_chain_order": [],
            "models": models,
            "task_routes": task_routes,
        }
    return {"roles": roles_out, "policy_dict": policy_dict,
            "muse_roles": muse_roles, "unavailable": unavailable}


def to_routing_policy_dict(profile, ready_candidates=None, *, ready=None):
    """現行 RoutingPolicy 用辞書へ変換する。全工程 Muse なら None。

    ready_candidates 指定時はその候補のみ。unknown billing は除外、
    metered は allow_metered のときだけ含める。
    """
    plan = execution_plan(
        profile,
        ready=ready_candidates if ready_candidates is not None else ready)
    return plan["policy_dict"]


# ---------------------------------------------------------------------------
# ユーザー別保存
# ---------------------------------------------------------------------------

def _reject_duplicate_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ProfileError(f"重複キー: {key!r}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ProfileError(f"不正な JSON 定数: {value}")


_STRIP_KEYS = {"memo", "notes", "history", "runtime", "discovery",
               "consent", "pending", "grants", "realpath", "sha256"}


def _strip_export_fields(obj):
    if isinstance(obj, dict):
        return {k: _strip_export_fields(v) for k, v in obj.items()
                if k not in _STRIP_KEYS and not _CREDENTIAL_KEY_RE.search(k)}
    if isinstance(obj, list):
        return [_strip_export_fields(v) for v in obj]
    return obj


class ProfileStore:
    """root/private/ai/<scope>/ 配下のプロファイル保存。

    profile.local.json / draft.local.json / runtime.local.json を扱う。
    更新はロック下で expected_revision を照合し、同一ディレクトリ内の
    一時ファイルから原子的に置換する (ファイル 0600 / ディレクトリ 0700)。
    破損・未対応バージョンでは元データを残して ProfileError。
    """

    def __init__(self, root, scope: str = "default"):
        if not isinstance(scope, str) or not _SCOPE_RE.match(scope) \
                or ".." in scope or len(scope) > 100:
            raise ProfileError(f"scope が不正: {scope!r}")
        self.root = Path(root)
        self.scope = scope
        self.dir = self.root / "private" / "ai" / scope
        self.directory = self.dir
        self.profile_path = self.dir / "profile.local.json"
        self.draft_path = self.dir / "draft.local.json"
        self.runtime_path = self.dir / "runtime.local.json"
        self.discovery_path = self.dir / "discovery.local.json"
        self.consent_path = self.dir / "consent.local.json"
        self.pending_path = self.dir / "pending.local.json"
        # VM内だけの状態ファイル (export しない・import 時に削除する)
        self.local_state_paths = {
            "runtime": self.runtime_path,
            "discovery": self.discovery_path,
            "consent": self.consent_path,
            "pending": self.pending_path,
        }
        self._lock_path = self.dir / ".profile.lock"

    # -- 内部 ------------------------------------------------------------
    def _ensure_dir(self) -> None:
        for path in (self.root / "private", self.root / "private" / "ai",
                     self.dir):
            path.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass

    @contextmanager
    def _locked(self):
        self._ensure_dir()
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                os.chmod(self._lock_path, 0o600)
            except OSError:
                pass
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_json(self, path: Path):
        """ファイルが無ければ None。破損時は元を残して ProfileError。"""
        if not path.exists():
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ProfileError(f"{path.name}: 読めない ({exc})") from exc
        try:
            return json.loads(text, object_pairs_hook=_reject_duplicate_keys,
                              parse_constant=_reject_constant)
        except ProfileError:
            raise
        except ValueError as exc:
            raise ProfileError(f"{path.name}: 破損している ({exc})") from exc

    def _atomic_write(self, path: Path, data: dict) -> None:
        self._ensure_dir()
        fd, tmp_name = tempfile.mkstemp(dir=str(self.dir),
                                        prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, path)
            os.chmod(path, 0o600)
            dir_fd = os.open(self.dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _current_revision(self, path: Path, *, allow_incomplete: bool):
        raw = self._read_json(path)
        if raw is None:
            return None, None
        # 破損・未対応バージョンの既存ファイルは上書きせず保留する
        current = validate_profile(raw, allow_incomplete=allow_incomplete)
        return current, current["revision"]

    def _save(self, path: Path, data, expected_revision, *,
              allow_incomplete: bool) -> dict:
        if expected_revision is not None and (
                isinstance(expected_revision, bool)
                or not isinstance(expected_revision, int)
                or expected_revision < 0):
            raise ProfileError("expected_revision: 0以上の整数または None")
        normalized = validate_profile(data, allow_incomplete=allow_incomplete)
        with self._locked():
            _, current_revision = self._current_revision(
                path, allow_incomplete=allow_incomplete)
            if current_revision is not None and expected_revision is None:
                raise RevisionConflict(
                    "expected_revision が必須: 既存設定の上書きは元にした版が要る")
            if expected_revision is not None:
                effective_current = current_revision if current_revision is not None else 0
                if expected_revision != effective_current:
                    raise RevisionConflict(
                        f"revision 競合: expected={expected_revision} "
                        f"current={effective_current}")
            base = current_revision if current_revision is not None \
                else normalized["revision"]
            normalized["revision"] = base + 1
            self._atomic_write(path, normalized)
            return copy.deepcopy(normalized)

    # -- 確定プロファイル --------------------------------------------------
    def load(self):
        raw = self._read_json(self.profile_path)
        if raw is None:
            return None
        return validate_profile(raw, allow_incomplete=False)

    def save(self, data, expected_revision=None) -> dict:
        return self._save(self.profile_path, data, expected_revision,
                          allow_incomplete=False)

    # -- 下書き ------------------------------------------------------------
    def load_draft(self):
        raw = self._read_json(self.draft_path)
        if raw is None:
            return None
        return validate_profile(raw, allow_incomplete=True)

    def save_draft(self, data, expected_revision=None) -> dict:
        return self._save(self.draft_path, data, expected_revision,
                          allow_incomplete=True)

    # -- 実行時状態 (VM 内のみ。持ち込んだ ready は信用しない) --------------
    def load_runtime(self):
        raw = self._read_json(self.runtime_path)
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ProfileError("runtime.local.json: 辞書であること")
        return raw

    def save_runtime(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ProfileError("runtime: 辞書であること")
        with self._locked():
            self._atomic_write(self.runtime_path, copy.deepcopy(data))
        return copy.deepcopy(data)

    def update_runtime(self, fn):
        """確認済み状態の読取・判定・書込みを1つの排他的な更新として行う (P0-03)。

        fn(data) は data (dict) を直接書き換え、結果を返す。fn の中で
        この store の排他処理を呼ばないこと。"""
        with self._locked():
            raw = self._read_json(self.runtime_path)
            if raw is not None and not isinstance(raw, dict):
                raise ProfileError("runtime.local.json: 辞書であること")
            data = raw if raw is not None else {}
            result = fn(data)
            self._atomic_write(self.runtime_path, data)
        return result

    def clear_runtime(self) -> None:
        with self._locked():
            try:
                self.runtime_path.unlink()
            except FileNotFoundError:
                pass

    # -- VM内状態 (discovery / consent / pending) ----------------------------
    # パス・ハッシュ・許可・保留記録はここだけに置く。profile にも
    # export にも入れない。ファイル 0600 / ディレクトリ 0700 は共通処理。
    def load_local_state(self, name: str):
        path = self.local_state_paths[name]
        raw = self._read_json(path)
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ProfileError(f"{path.name}: 辞書であること")
        return raw

    def save_local_state(self, name: str, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ProfileError(f"{name}: 辞書であること")
        with self._locked():
            self._atomic_write(self.local_state_paths[name],
                               copy.deepcopy(data))
        return copy.deepcopy(data)

    def update_local_state(self, name: str, fn):
        """VM内状態の読取・判定・更新を1つの排他的な更新として行う。

        fn(data) は data (dict) を直接書き換え、結果を返す。fn の中で
        この store を呼ばないこと (ロックが入れ子になるため)。"""
        path = self.local_state_paths[name]
        with self._locked():
            raw = self._read_json(path)
            if raw is not None and not isinstance(raw, dict):
                raise ProfileError(f"{path.name}: 辞書であること")
            data = raw if raw is not None else {}
            result = fn(data)
            self._atomic_write(path, data)
        return result

    # -- VM世代 (import で入れ替わるたびに増える。結果・許可の取り違え防止) ----
    @property
    def meta_path(self) -> Path:
        return self.dir / "meta.local.json"

    def _load_or_init_meta(self) -> dict:
        raw = self._read_json(self.meta_path)
        meta = dict(raw) if isinstance(raw, dict) else {}
        if not isinstance(meta.get("vm_generation"), int):
            meta["vm_generation"] = 0
        if not isinstance(meta.get("vm_id"), str) or not meta["vm_id"]:
            meta["vm_id"] = uuid.uuid4().hex
        return meta

    def vm_id(self) -> str:
        """VM間で重複しないストア識別子 (P0-05)。"""
        raw = self._read_json(self.meta_path)
        if isinstance(raw, dict) and isinstance(raw.get("vm_id"), str) \
                and raw["vm_id"]:
            return raw["vm_id"]
        with self._locked():
            meta = self._load_or_init_meta()
            self._atomic_write(self.meta_path, meta)
            return meta["vm_id"]

    def vm_generation(self) -> int:
        raw = self._read_json(self.meta_path)
        if isinstance(raw, dict) and isinstance(raw.get("vm_generation"), int):
            return raw["vm_generation"]
        return 0

    def _bump_vm_generation_locked(self) -> int:
        meta = self._load_or_init_meta()
        meta["vm_generation"] = int(meta["vm_generation"]) + 1
        self._atomic_write(self.meta_path, meta)
        return meta["vm_generation"]

    def clear_local_state(self, name: str | None = None) -> None:
        names = [name] if name else list(self.local_state_paths)
        with self._locked():
            for key in names:
                try:
                    self.local_state_paths[key].unlink()
                except FileNotFoundError:
                    pass

    def load_discovery(self):
        return self.load_local_state("discovery")

    def save_discovery(self, data: dict) -> dict:
        return self.save_local_state("discovery", data)

    def load_consent(self):
        return self.load_local_state("consent")

    def save_consent(self, data: dict) -> dict:
        return self.save_local_state("consent", data)

    def load_pending(self):
        return self.load_local_state("pending")

    def save_pending(self, data: dict) -> dict:
        return self.save_local_state("pending", data)

    # -- 書き出し / 取り込み -----------------------------------------------
    def export_profile(self) -> dict:
        """持ち出してよい設定だけを返す (認証・履歴・メモ除外)。

        復元時の従量課金は無効に戻すため allow_metered=False にする。
        """
        current = self.load()
        if current is None:
            raise ProfileError("書き出すプロファイルが未保存")
        exported = _strip_export_fields(current)
        exported["allow_metered"] = False
        exported["revision"] = 0
        return validate_profile(exported, allow_incomplete=False)

    def import_profile(self, data, expected_revision=None) -> dict:
        """検証して取り込む。allow_metered=False に戻し VM内状態を全削除。

        取り込みを契機にコマンドは実行しない。再確認が必要な状態になる。
        """
        if not isinstance(data, dict):
            raise ProfileError("import: 辞書であること")
        _scan_credential_keys(data)  # 認証情報らしきキーは黙って落とさず拒否
        cleaned = _strip_export_fields(copy.deepcopy(data))
        cleaned["allow_metered"] = False
        normalized = validate_profile(cleaned, allow_incomplete=False)
        with self._locked():
            # 取込・VM世代の更新・VM内状態の削除を1つの排他区間で行う。
            # 取込の途中で古い許可・確認状態を使った実行が割り込まない。
            _, current_revision = self._current_revision(
                self.profile_path, allow_incomplete=False)
            if current_revision is not None and expected_revision is None:
                raise RevisionConflict(
                    "expected_revision が必須: 既存設定の上書きは元にした版が要る")
            if expected_revision is not None:
                if isinstance(expected_revision, bool) \
                        or not isinstance(expected_revision, int) \
                        or expected_revision < 0:
                    raise ProfileError("expected_revision: 0以上の整数または None")
                effective = current_revision if current_revision is not None else 0
                if expected_revision != effective:
                    raise RevisionConflict(
                        f"revision 競合: expected={expected_revision} "
                        f"current={effective}")
            base = current_revision if current_revision is not None \
                else normalized["revision"]
            normalized["revision"] = base + 1
            self._bump_vm_generation_locked()
            for key in self.local_state_paths:
                try:
                    self.local_state_paths[key].unlink()
                except FileNotFoundError:
                    pass
            self._atomic_write(self.profile_path, normalized)
            saved = copy.deepcopy(normalized)
        return saved
