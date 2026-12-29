"""Muse の推奨 (候補からの選定) と、その検証・適用。

推奨は本人が有効にした候補内だけから選ぶ。根拠のない性能主張はせず、
性能差が未確認なら候補順 (custom では custom_order) で仮提案する。
手動固定した工程は再提案・変更の対象外。
"""
from __future__ import annotations

import copy

from .profile import (ALL_ROLES, CORE_ROLES, EFFORTS, EXTRA_ROLES,
                      MUSE_TARGET, PREFERENCES, ProfileError, muse_enabled,
                      same_model, validate_profile)

__all__ = ["recommend", "validate_recommendation", "apply_recommendation",
           "DEFAULT_EFFORTS"]

DEFAULT_EFFORTS = {
    "design": "high",
    "implementation": "medium",
    "review": "high",
    "requirements": "high",
    "research": "high",
    "tests": "medium",
    "debug": "high",
    "second_review": "high",
    "final_qa": "high",
    "routine": "low",
}

_REC_FIELDS = {"role", "candidate_id", "target", "effort", "reason",
               "evidence", "provisional"}


def _eligible_candidates(profile: dict) -> list:
    """推奨対象にできる候補ID (候補順)。課金違反・無効化は除外。"""
    out = []
    for cand_id, cand in profile["candidates"].items():
        if not cand.get("enabled", True):
            continue
        conn = profile["connections"].get(cand["connection"]) or {}
        if not conn.get("enabled", True):
            continue
        billing = conn.get("billing")
        if billing == "subscription_only":
            out.append(cand_id)
        elif billing == "metered" and profile.get("allow_metered"):
            out.append(cand_id)
        # unknown / null は実行保留のため推奨しない
    return out


def _ordered_candidates(profile: dict, role: str, preference: str,
                        eligible: list) -> list:
    """推奨候補の並び。Muse は有効なときだけ一級候補として入る。

    custom は custom_order どおり (無効な Muse は書いてあっても除く)、
    economy は Muse が先頭、その他は外部候補の後ろ。
    """
    muse = [MUSE_TARGET] if muse_enabled(profile) else []
    if preference == "custom":
        order = profile.get("custom_order")
        if isinstance(order, dict):
            wanted = order.get(role) or []
        elif isinstance(order, list):
            wanted = order
        else:
            wanted = []
        ordered = [c for c in wanted
                   if (c == MUSE_TARGET and muse) or c in eligible]
        ordered += [c for c in eligible if c not in ordered]
        ordered += [c for c in muse if c not in ordered]
        return ordered
    if preference == "economy":
        return muse + list(eligible)
    return list(eligible) + muse


def _is_manual_fixed(profile: dict, role: str) -> bool:
    entry = profile["roles"].get(role) or {}
    return entry.get("mode") == "manual" and entry.get("target") is not None


def recommend(profile_or_draft, *, preference=None) -> list:
    """工程ごとの推奨を返す。

    返り値: [{role, candidate_id, effort, reason, evidence, provisional}]
    手動固定の工程は除外。候補ゼロなら空 (muse_only 指定時は @muse を提案)。
    レビューは条件が同等なら実装と異なるモデルを優先する。
    """
    profile = validate_profile(profile_or_draft, allow_incomplete=True)
    effective_preference = preference if preference is not None \
        else (profile.get("preference") or "balanced")
    if effective_preference not in PREFERENCES:
        raise ProfileError(
            f"preference: 未知 {effective_preference!r} (許容 {PREFERENCES})")
    if effective_preference == "custom" and not profile.get("custom_order"):
        raise ProfileError("preference=custom では custom_order が必須")

    roles = [r for r in ALL_ROLES
             if r in CORE_ROLES
             or (r in profile["roles"]
                 and profile["roles"][r].get("enabled", True))]
    targets = [r for r in roles if not _is_manual_fixed(profile, r)]
    if not targets:
        return []

    eligible = _eligible_candidates(profile)
    if not eligible and not muse_enabled(profile):
        return []

    # 実装担当 (固定・既存・推奨) をレビューの同一性判定に使う
    impl_entry = profile["roles"].get("implementation") or {}
    impl_target = impl_entry.get("target") if _is_manual_fixed(
        profile, "implementation") else None

    recs = []
    for role in targets:  # design → implementation → review の順
        ordered = _ordered_candidates(
            profile, role, effective_preference, eligible)
        if not ordered:
            continue
        chosen = ordered[0]
        evidence = ["custom_order" if effective_preference == "custom"
                    else "candidate_order"]
        reason = ("本人の優先順位 (custom_order) に基づく仮提案"
                  if effective_preference == "custom"
                  else "性能差は未確認のため候補順に基づく仮提案")
        if role == "review" and impl_target:
            distinct = [c for c in ordered
                        if same_model(profile, impl_target, c) is False]
            if distinct:
                if distinct[0] != chosen:
                    evidence.append("distinct_from_implementation")
                    reason = ("実装と異なるモデルを優先した仮提案"
                              "（性能差は未確認）")
                chosen = distinct[0]
            elif profile.get("require_distinct_reviewer"):
                # 独立レビュー必須で別モデルが無い/不明なら提案しない
                continue
            elif same_model(profile, impl_target, chosen) is True:
                evidence.append("same_model_as_implementation")
                reason = ("候補が同一モデルのみのため、同一モデルによる"
                          "再確認として仮提案")
            else:
                evidence.append("model_identity_unknown")
                reason = ("実装との同一性が未確認のため候補順に基づく仮提案")
        if chosen == MUSE_TARGET:
            # Muse の思考量は指定なし (null)。ホストの思考量は
            # この仕組みから操作できず、目安として渡すだけ。
            evidence = evidence + ["muse_host"]
            if not eligible:
                reason = "外部候補がないため、Muse担当を仮提案"
        recs.append({
            "role": role,
            "candidate_id": chosen,
            "effort": None if chosen == MUSE_TARGET
                      else DEFAULT_EFFORTS[role],
            "reason": reason,
            "evidence": evidence,
            "provisional": True,
        })
        if role == "implementation":
            impl_target = chosen
    return recs


def validate_recommendation(profile, recs) -> list:
    """推奨をローカルで検証し、正規化したリストを返す。

    候補外ID・手動固定の変更・無効な思考量・料金制約違反は ProfileError。
    """
    prof = validate_profile(profile, allow_incomplete=True)
    if not isinstance(recs, list):
        raise ProfileError("recommendation: リストであること")
    eligible = set(_eligible_candidates(prof))
    out, seen_roles = [], set()
    impl_target = None
    impl_entry = prof["roles"].get("implementation") or {}
    if _is_manual_fixed(prof, "implementation"):
        impl_target = impl_entry.get("target")
    for rec in recs:  # 実装の推奨先を先に確定させる
        if isinstance(rec, dict) and rec.get("role") == "implementation":
            impl_target = rec.get("candidate_id", rec.get("target"))

    for i, rec in enumerate(recs):
        where = f"recommendation[{i}]"
        if not isinstance(rec, dict):
            raise ProfileError(f"{where}: 辞書であること")
        unknown = set(rec) - _REC_FIELDS
        if unknown:
            raise ProfileError(f"{where}: 未知フィールド {sorted(unknown)}")
        role = rec.get("role")
        if role not in ALL_ROLES:
            raise ProfileError(f"{where}.role: 未知の工程 {role!r}")
        if role in seen_roles:
            raise ProfileError(f"{where}.role: 工程が重複 {role!r}")
        seen_roles.add(role)
        if _is_manual_fixed(prof, role):
            raise ProfileError(f"{where}: 手動固定の工程は変更できない {role!r}")
        candidate_id = rec.get("candidate_id", rec.get("target"))
        if candidate_id == MUSE_TARGET and not muse_enabled(prof):
            raise ProfileError(
                f"{where}.candidate_id: Muse が有効化されていない")
        if candidate_id != MUSE_TARGET and candidate_id not in prof["candidates"]:
            raise ProfileError(f"{where}.candidate_id: 候補外 {candidate_id!r}")
        if candidate_id != MUSE_TARGET and candidate_id not in eligible:
            cand = prof["candidates"][candidate_id]
            conn = prof["connections"].get(cand["connection"]) or {}
            if conn.get("billing") == "metered" and not prof.get("allow_metered"):
                raise ProfileError(
                    f"{where}.candidate_id: 従量課金が未許可 {candidate_id!r}")
            if conn.get("billing") not in ("subscription_only", "metered"):
                raise ProfileError(
                    f"{where}.candidate_id: 課金区分が不明で実行保留 {candidate_id!r}")
            raise ProfileError(
                f"{where}.candidate_id: 無効化された候補 {candidate_id!r}")
        effort = rec.get("effort", DEFAULT_EFFORTS[role])
        if effort is not None and effort not in EFFORTS:
            raise ProfileError(
                f"{where}.effort: 未知の思考量 {effort!r} (許容 {EFFORTS} または null)")
        reason = rec.get("reason", "")
        if reason is None:
            reason = ""
        if not isinstance(reason, str):
            raise ProfileError(f"{where}.reason: 文字列であること")
        evidence = rec.get("evidence", [])
        if evidence is None:
            evidence = []
        elif isinstance(evidence, str):
            evidence = [evidence]
        elif isinstance(evidence, list) and all(
                isinstance(e, str) for e in evidence):
            evidence = list(evidence)
        else:
            raise ProfileError(f"{where}.evidence: 文字列または文字列リストであること")
        provisional = rec.get("provisional", True)
        if not isinstance(provisional, bool):
            raise ProfileError(f"{where}.provisional: 真偽値であること")
        if role == "review" and prof.get("require_distinct_reviewer") \
                and impl_target and candidate_id:
            same = same_model(prof, impl_target, candidate_id)
            if same is True:
                raise ProfileError(
                    f"{where}: 独立レビュー必須だが実装と同一モデル")
            if same is None:
                raise ProfileError(
                    f"{where}: 独立レビュー必須だが実装との同一性が不明")
        out.append({"role": role, "candidate_id": candidate_id,
                    "effort": effort, "reason": reason,
                    "evidence": evidence, "provisional": provisional})
    return out


def apply_recommendation(profile, recs) -> dict:
    """推奨を適用した新プロファイルを返す。手動固定は不変。

    適用した工程は mode=muse_recommended になる。元の profile は変更しない。
    """
    try:
        prof = validate_profile(profile, allow_incomplete=False)
        was_complete = True
    except ProfileError:
        prof = validate_profile(profile, allow_incomplete=True)
        was_complete = False
    normalized_recs = validate_recommendation(prof, recs)
    new_profile = copy.deepcopy(prof)
    for rec in normalized_recs:
        role = rec["role"]
        entry = dict(new_profile["roles"].get(role) or {})
        entry["mode"] = "muse_recommended"
        entry["target"] = rec["candidate_id"]
        entry["effort"] = rec["effort"]
        if rec["reason"]:
            entry["reason"] = rec["reason"]
        entry.setdefault("on_unavailable", "ask")
        alternatives = [a for a in (entry.get("alternatives") or [])
                        if a.get("target") != rec["candidate_id"]]
        entry["alternatives"] = alternatives
        if entry["on_unavailable"] == "fallback" and not alternatives:
            entry["on_unavailable"] = "ask"
        entry["enabled"] = True
        new_profile["roles"][role] = entry
    return validate_profile(new_profile, allow_incomplete=not was_complete)
