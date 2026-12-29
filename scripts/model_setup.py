#!/usr/bin/env python3
"""モデル選択の会話用入口（Museが呼ぶ。ユーザーにCLI操作は要求しない）。

    python3 scripts/model_setup.py <操作> --json --root . --scope default

操作: show / preview / recommend / apply / prepare / verify / plan /
      run-stage / resume / export / import / detect / consent
標準入力からJSONオブジェクトを1件受け、標準出力にJSONを1件だけ返す。
共通結果は status / reason_code / revision / roles / next_actions を含む。
終了コード: 成功0 / 内部失敗1 / 入力不正2 / 保留3 / 版競合4。

安全上の約束:
- 入力JSONの自己申告（approved 等）で外部実行・課金・送信を有効化しない。
  承認・接続確認の状態は入力から受け取らず、未確認は未確認として保留する。
- prepare は計画表示のみ（通信・導入・認証はしない）。
- verify は登録済みアダプターが無ければ unverified として保留する。
- run-stage は実行器が未登録のため、外部担当は保留、@muse 担当は
  pending_host として保留する。実接続は権限のある環境のアダプターで行う。
- 設定内に認証情報を持たせない。出力からも秘密らしいキーは除く。
- 既存CLIの検出・状態確認・外部送信は段階制の許可が要る。許可を
  付与できるのはホストが組み立てる argv ``--host-consent`` だけ
  (local_probe:<系統> / auth_check:<接続> / send:<接続>)。
  検出では起動・ログイン・通信をせず、選ばれていない系統は調べない。
  Muse 自身も初回選択・推奨・保存・実行計画で一級候補として扱い、
  Muse担当は pending_host (ホストが今やる合図) として保留する。
"""
from __future__ import annotations

import argparse
import copy
import inspect
import json
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OPERATIONS = ("show", "preview", "recommend", "apply", "prepare", "verify",
              "plan", "run-stage", "resume", "export", "import",
              "detect", "consent")

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_INVALID = 2
EXIT_HELD = 3
EXIT_CONFLICT = 4

# 入力JSONで自己申告されても効力を持たせないキー（承認・確認済み・課金許可）。
_SELF_DECLARED_KEYS = {
    "approved", "approval", "authorize", "authorized", "consent",
    "allow_external", "allow_send", "allow_metered_approved",
    "execute_approved", "execution_approved", "send_approved",
    "billing_approved", "ready", "verified", "authenticated",
    "connection_ready", "runtime", "runtime_state",
    "host_consent", "consent_grants", "grants", "send_approved",
    "auth_check_approved", "local_probe_approved", "discovery",
    "pending", "realpath", "sha256",
}
# 出力に含めないキー（認証情報・端末固有情報）。
_SECRET_KEYS = {
    "token", "access_token", "refresh_token", "password", "secret",
    "api_key", "apikey", "credential", "credentials", "auth_url",
    "authorization", "cookie", "session", "private_key",
}


# --------------------------------------------------------------------------
# 小物: 正規化・抽出
# --------------------------------------------------------------------------

def _strip_self_declared(value):
    """承認・確認済みの自己申告キーを再帰的に取り除く（効力を持たせない）。"""
    if isinstance(value, dict):
        return {k: _strip_self_declared(v) for k, v in value.items()
                if str(k).lower() not in _SELF_DECLARED_KEYS}
    if isinstance(value, list):
        return [_strip_self_declared(v) for v in value]
    return value


def _scrub(value):
    """出力用に秘密らしいキーを再帰的に除く。"""
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()
                if str(k).lower() not in _SECRET_KEYS}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value


def _as_dict(value):
    """dict / dataclass / オブジェクトを素のdict（または素の値）へ寄せる。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _as_dict(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_as_dict(v) for v in value]
    for method in ("to_dict", "model_dump", "as_dict"):
        fn = getattr(value, method, None)
        if callable(fn):
            try:
                return _as_dict(fn())
            except Exception:
                pass
    if hasattr(value, "__dataclass_fields__"):
        return {name: _as_dict(getattr(value, name))
                for name in value.__dataclass_fields__}
    if hasattr(value, "__dict__"):
        return {k: _as_dict(v) for k, v in vars(value).items()
                if not k.startswith("_")}
    return str(value)


def _revision_of(*sources):
    for src in sources:
        data = _as_dict(src)
        if isinstance(data, dict):
            for key in ("revision", "profile_revision", "expected_revision"):
                if isinstance(data.get(key), int):
                    return data[key]
    return None


def _roles_of(*sources):
    """profile / plan / result のどれからでも roles 辞書を取り出す。"""
    for src in sources:
        data = _as_dict(src)
        if not isinstance(data, dict):
            continue
        roles = data.get("roles")
        if isinstance(roles, dict) and roles:
            return _scrub(roles)
        # plan が工程名→内容の辞書そのものの場合
        core = {"design", "implementation", "review"}
        if core & set(data) and all(isinstance(data.get(k), dict)
                                    for k in core & set(data)):
            return _scrub({k: data[k] for k in data
                           if isinstance(data[k], dict)})
        for key in ("profile", "plan", "result", "recommendation"):
            inner = data.get(key)
            if isinstance(inner, dict):
                found = _roles_of(inner)
                if found:
                    return found
    return {}


def _result(status, reason_code, exit_code, *, revision=None, roles=None,
            next_actions=None, **extra):
    out = {
        "status": status,
        "reason_code": reason_code,
        "revision": revision,
        "roles": roles or {},
        "next_actions": list(next_actions or []),
    }
    out.update(extra)
    return _scrub(out), exit_code


def _ok(reason_code="ok", **kw):
    return _result("ok", reason_code, EXIT_OK, **kw)


def _held(reason_code, **kw):
    return _result("held", reason_code, EXIT_HELD, **kw)


def _invalid(reason_code="invalid_input", **kw):
    return _result("invalid", reason_code, EXIT_INVALID, **kw)


def _call(fn, *args, **kwargs):
    """引数の個数・名前が想定と少し違っても呼べるようにする薄いラッパー。

    位置引数はシグネチャの必須数に合わせて切り詰め、キーワードは
    受け付ける名前だけに絞る（**kwargs があればそのまま渡す）。
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = list(sig.parameters.values())
    positional = [p for p in params
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    has_var_kw = any(p.kind == p.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind == p.VAR_POSITIONAL for p in params)
    if not has_var_pos and len(args) > len(positional):
        args = args[:len(positional)]
    if not has_var_kw:
        accepted = {p.name for p in params
                    if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}
        already = {positional[i].name for i in range(min(len(args), len(positional)))}
        kwargs = {k: v for k, v in kwargs.items()
                  if k in accepted and k not in already}
    return fn(*args, **kwargs)


def _ordered_pair(fn, named):
    """2引数関数の第1・第2引数を、パラメータ名から決めて呼ぶ。

    named は {概念名: 値}。パラメータ名に概念名が含まれればその値を渡す。
    """
    try:
        params = [p.name for p in inspect.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        params = []
    if len(params) >= 2:
        args = []
        used = set()
        for name in params[:2]:
            for concept, value in named.items():
                if concept in name and concept not in used:
                    args.append(value)
                    used.add(concept)
                    break
            else:
                args.append(None)
        if all(a is not None for a in args):
            return fn(*args)
    values = list(named.values())
    return fn(*values[:2])


# --------------------------------------------------------------------------
# 実装モジュールへの接続
# --------------------------------------------------------------------------

class _Unavailable(Exception):
    """モデル選択の実装モジュールが読み込めない。"""


def _load_modules():
    try:
        from agent_large.airoute import (adapters, consent, discovery,
                                         profile, selection, workflow)
    except Exception as exc:  # 未統合・破損時は内部失敗として正直に返す
        raise _Unavailable(str(exc)) from exc
    return profile, selection, adapters, workflow, consent, discovery


def _store(profile_mod, root, scope):
    return _call(profile_mod.ProfileStore, Path(root), scope,
                 root=Path(root), scope=scope)


def _load_profile(store):
    """保存済みプロフィール（dict）または None。破損時は例外をそのまま出す。"""
    loaded = _call(store.load)
    data = _as_dict(loaded)
    return data if isinstance(data, dict) and data else None


def _load_draft(store):
    fn = getattr(store, "load_draft", None)
    if not callable(fn):
        return None
    data = _as_dict(_call(fn))
    return data if isinstance(data, dict) and data else None


def _profile_from_input(payload):
    for key in ("profile", "draft", "data", "export", "imported"):
        value = payload.get(key)
        if isinstance(value, dict) and value:
            return copy.deepcopy(value)
    # 入力そのものがプロフィールらしい形ならそれを使う
    if any(k in payload for k in ("roles", "candidates", "connections",
                                  "schema_version")):
        return {k: copy.deepcopy(v) for k, v in payload.items()
                if k not in ("expected_revision", "job_id", "role",
                             "prompt", "connection", "connection_id")}
    return None


def _validate(profile_mod, data, *, allow_incomplete=False):
    """検証して正規化済みdictを返す。不正なら ProfileError 等を出す。"""
    validated = _call(profile_mod.validate_profile, copy.deepcopy(data),
                      allow_incomplete=allow_incomplete)
    result = _as_dict(validated)
    if isinstance(result, dict) and result:
        return result
    if result is False:
        raise profile_mod.ProfileError("プロフィールが不正です")
    return copy.deepcopy(data)


def _is_complete(profile):
    roles = (profile or {}).get("roles") or {}
    return all(isinstance(roles.get(r), dict) and roles[r].get("target")
               for r in ("design", "implementation", "review"))


def _external_targets(profile):
    """@muse 以外の担当候補ID一覧。"""
    out = []
    for role in ((profile or {}).get("roles") or {}).values():
        if isinstance(role, dict):
            target = role.get("target")
            if target and target != "@muse" and target not in out:
                out.append(target)
            for alt in role.get("alternatives") or []:
                if isinstance(alt, dict):
                    t = alt.get("target")
                    if t and t != "@muse" and t not in out:
                        out.append(t)
    return out


def _connection_of(profile, candidate_id):
    cand = ((profile or {}).get("candidates") or {}).get(candidate_id) or {}
    return cand.get("connection") if isinstance(cand, dict) else None


def _diff_roles(before, after):
    diff = {}
    before_roles = (before or {}).get("roles") or {}
    after_roles = (after or {}).get("roles") or {}
    for role in sorted(set(before_roles) | set(after_roles)):
        if before_roles.get(role) != after_roles.get(role):
            diff[role] = {"before": before_roles.get(role),
                          "after": after_roles.get(role)}
    return _scrub(diff)



# --------------------------------------------------------------------------
# 既存CLI検出・段階制許可・Muse選択肢
# --------------------------------------------------------------------------

def _now(ctx):
    return float(ctx["now"]) if ctx.get("now") is not None else time.time()


def _saved_or_draft(ctx):
    return _load_profile(ctx["store"]) or _load_draft(ctx["store"])


def _muse_enabled(ctx, profile):
    fn = getattr(ctx["profile"], "muse_enabled", None)
    if callable(fn):
        return bool(fn(profile or {}))
    return bool((profile or {}).get("muse_only"))


def _choices(ctx, profile):
    """初回選択肢。先頭は必ず Muse (追加接続なし・追加費用なし)。"""
    discovery = ctx["discovery"]
    selected = set(discovery.selected_families(profile or {}))
    entries = discovery.load_entries(ctx["store"])
    choices = [{
        "id": "@muse", "kind": "host",
        "label": "Muse（このアシスタント自身）",
        "status": "ready_host", "needs_connection": False,
        "extra_cost": "none",
        "selected": _muse_enabled(ctx, profile),
    }]
    for family in ("chatgpt", "claude", "google", "other"):
        fam_entries = [e for e in entries.values()
                       if isinstance(e, dict) and e.get("family") == family
                       and e.get("state") != "not_probed"]
        if any(e.get("found") for e in fam_entries):
            status = "detected"
        elif any(e.get("state") == "not_found" for e in fam_entries):
            status = "not_found"
        elif family in selected:
            status = "selected_not_probed"
        else:
            status = "not_selected"
        choices.append({
            "id": family, "kind": "family",
            "label": discovery.FAMILY_LABELS[family],
            "status": status, "needs_connection": True,
            "selected": family in selected,
        })
    choices.append({"id": "later", "kind": "later", "label": "あとで設定",
                    "status": "available", "needs_connection": False,
                    "selected": False})
    return choices


def _detection_block(ctx, profile):
    """検出の現在地。ここでは which も stat もしない (表示だけ)。"""
    discovery = ctx["discovery"]
    selected = discovery.selected_families(profile or {})
    known_selected = [f for f in selected if f != "other"]
    entries = discovery.load_entries(ctx["store"])
    probed = {aid: discovery.sanitized_entry(e)
              for aid, e in entries.items()
              if isinstance(e, dict) and e.get("state") != "not_probed"}
    if not selected:
        return {"state": "nothing_selected", "selected_families": [],
                "needs_consent": None, "question": None, "entries": {}}
    if not known_selected:
        return {"state": "no_known_cli", "selected_families": selected,
                "needs_consent": None, "question": None, "entries": probed}
    if probed:
        state = "detected" if any(e.get("found") for e in probed.values()) \
            else "not_found"
        return {"state": state, "selected_families": selected,
                "needs_consent": None, "question": None, "entries": probed}
    labels = "・".join(discovery.FAMILY_LABELS[f] for f in known_selected)
    return {
        "state": "not_probed", "selected_families": selected,
        "needs_consent": "local_probe",
        "question": (f"{labels}のCLIがこのVMにあるか確認していい？"
                     "起動・ログイン・通信はしないで、置き場所を見るだけだよ。"),
        "entries": {},
    }


def _runtime_map(ctx, profile):
    """確認済み状態 (候補ID→状態)。入力の自己申告は使わない。

    adapter / billing が確認時と変わった接続の状態は無効として落とす。
    """
    if ctx.get("runtime") is not None:
        return dict(ctx["runtime"])
    raw = ctx["store"].load_runtime() or {}
    candidates = raw.get("candidates")
    if not isinstance(candidates, dict):
        # 旧形式 (候補ID→状態の平坦な辞書) も読む
        candidates = {k: v for k, v in raw.items() if isinstance(v, str)}
        meta = {}
    else:
        meta = raw.get("connections") or {}
    out = {}
    conns = (profile or {}).get("connections") or {}
    cand_map = (profile or {}).get("candidates") or {}
    for cand_id, status in candidates.items():
        conn_id = (cand_map.get(cand_id) or {}).get("connection")
        recorded = meta.get(conn_id) if conn_id else None
        if recorded is not None:
            conn = conns.get(conn_id) or {}
            if recorded.get("adapter") != conn.get("adapter") or \
                    recorded.get("billing") != conn.get("billing"):
                continue
        out[str(cand_id)] = status
    return out


def _save_runtime(ctx, profile, updates):
    raw = ctx["store"].load_runtime() or {}
    candidates = raw.get("candidates")
    if not isinstance(candidates, dict):
        candidates = {k: v for k, v in raw.items() if isinstance(v, str)}
    candidates.update(updates)
    conns = (profile or {}).get("connections") or {}
    meta = {cid: {"adapter": c.get("adapter"), "billing": c.get("billing")}
            for cid, c in conns.items() if isinstance(c, dict)}
    ctx["store"].save_runtime({"candidates": candidates, "connections": meta})


def _send_approved_set(ctx, profile):
    consent = ctx["consent"]
    approved = set()
    for conn_id in ((profile or {}).get("connections") or {}):
        if consent.find_grant(ctx["store"], profile, "send", conn_id,
                              now=_now(ctx)):
            approved.add(conn_id)
    return approved


def _mark_changed(ctx, profile, adapter):
    """実行ファイルの同一性が変わったら changed にし、許可を失効させる。"""
    entries = ctx["discovery"].load_entries(ctx["store"])
    if adapter in entries:
        entries[adapter] = {**entries[adapter], "state": "changed",
                            "reason_code": "binary_changed"}
        data = ctx["store"].load_discovery() or {}
        data["entries"] = entries
        ctx["store"].save_discovery(data)
    targets = [cid for cid, conn in
               ((profile or {}).get("connections") or {}).items()
               if isinstance(conn, dict) and conn.get("adapter") == adapter]
    if targets:
        ctx["consent"].invalidate_consent(
            ctx["store"], kinds=("auth_check", "send"), targets=targets)


def _identity_check(ctx, profile):
    """候補の実行ファイル同一性。記録が無ければ None (判定しない)。"""
    entries = ctx["discovery"].load_entries(ctx["store"])
    cand_map = (profile or {}).get("candidates") or {}
    conns = (profile or {}).get("connections") or {}

    def check(candidate_id):
        conn_id = (cand_map.get(candidate_id) or {}).get("connection")
        adapter = (conns.get(conn_id) or {}).get("adapter")
        entry = entries.get(adapter) if adapter else None
        if not isinstance(entry, dict) or not entry.get("found"):
            return None
        if entry.get("state") in ("changed", "untrusted_location"):
            return False
        if ctx["discovery"].identity_matches(entry):
            return True
        _mark_changed(ctx, profile, adapter)
        return False

    return check


def _invalidate_on_profile_change(ctx, old, new):
    """adapter / billing / allow_metered の変更で許可と確認状態を失効。"""
    if not old:
        return
    consent = ctx["consent"]
    old_conns = old.get("connections") or {}
    new_conns = new.get("connections") or {}
    changed = []
    for conn_id, conn in new_conns.items():
        before = old_conns.get(conn_id) or {}
        if before.get("adapter") != conn.get("adapter") or \
                before.get("billing") != conn.get("billing"):
            changed.append(conn_id)
    if changed:
        consent.invalidate_consent(
            ctx["store"], kinds=("auth_check", "send"), targets=changed)
        cand_map = new.get("candidates") or {}
        stale = [cid for cid, cand in cand_map.items()
                 if cand.get("connection") in changed]
        if stale:
            raw = ctx["store"].load_runtime() or {}
            candidates = raw.get("candidates")
            if isinstance(candidates, dict):
                for cid in stale:
                    candidates.pop(cid, None)
                raw["candidates"] = candidates
                ctx["store"].save_runtime(raw)
    if bool(old.get("allow_metered")) != bool(new.get("allow_metered")):
        consent.invalidate_consent(ctx["store"], kinds=("send",))


def _grant_host_consent(ctx, specs):
    """argv の許可を検証して記録する。不正なら ValueError。

    local_probe は本人が選んだ系統だけ、auth_check / send は保存済み
    プロファイルの接続だけを対象にできる (未選択探索の禁止)。
    """
    consent = ctx["consent"]
    parsed = consent.parse_host_consent(specs)
    if not parsed:
        return []
    saved = _load_profile(ctx["store"])
    selected = set(ctx["discovery"].selected_families(
        saved or _load_draft(ctx["store"]) or {}))
    for kind, targets in parsed:
        if kind == "local_probe":
            unselected = [t for t in targets if t not in selected]
            if unselected:
                raise ValueError(
                    f"選ばれていない系統は調べられない: {unselected}")
        else:
            conns = (saved or {}).get("connections") or {}
            unknown = [t for t in targets if t not in conns]
            if unknown:
                raise ValueError(f"保存済みでない接続への許可は不可: {unknown}")
    profile = saved or _load_draft(ctx["store"]) or {}
    return [consent.grant_consent(ctx["store"], kind, targets, profile,
                                  now=_now(ctx))
            for kind, targets in parsed]

# --------------------------------------------------------------------------
# 各操作
# --------------------------------------------------------------------------

def _op_show(ctx, payload):
    current = _load_profile(ctx["store"])
    if current is None:
        draft = _load_draft(ctx["store"])
        return _ok("unconfigured", revision=None,
                   roles=_roles_of(draft),
                   configured=False,
                   draft=_scrub(draft) if draft else None,
                   choices=_choices(ctx, draft),
                   detection=_detection_block(ctx, draft),
                   next_actions=[
                       "ask_user_which_ai_to_use",
                       "offer_muse_only_or_recommendation",
                       "save_draft_or_apply_when_user_decides",
                   ])
    return _ok("ok", revision=_revision_of(current),
               roles=_roles_of(current), configured=True,
               profile=_scrub(current),
               choices=_choices(ctx, current),
               detection=_detection_block(ctx, current),
               next_actions=["preview_or_recommend_to_change",
                             "prepare_selected_connections_only"])


def _op_preview(ctx, payload):
    current = _load_profile(ctx["store"])
    candidate = (_profile_from_input(payload) or _load_draft(ctx["store"])
                 or current)
    if candidate is None:
        return _held("unconfigured", revision=None,
                     next_actions=["ask_user_which_ai_to_use"])
    validated = _validate(ctx["profile"], candidate, allow_incomplete=True)
    complete = _is_complete(validated)
    external = _external_targets(validated)
    connections = sorted({c for c in
                          (_connection_of(validated, t) for t in external)
                          if c})
    return _ok("preview", revision=_revision_of(current, validated),
               roles=_roles_of(validated),
               complete=complete,
               diff=_diff_roles(current, validated),
               profile=_scrub(validated),
               connection_preparation_needed=connections,
               unverified_targets=external,
               next_actions=(["apply_when_user_confirms"]
                             if complete else
                             ["fill_missing_roles_or_save_draft"]))


def _op_recommend(ctx, payload):
    current = _load_profile(ctx["store"])
    base = (_profile_from_input(payload) or current
            or _load_draft(ctx["store"]))
    if base is None:
        return _held("unconfigured", revision=None,
                     next_actions=["ask_user_which_ai_to_use",
                                   "offer_muse_only"])
    base = _validate(ctx["profile"], base, allow_incomplete=True)
    candidates = base.get("candidates") or {}
    if not candidates and not _muse_enabled(ctx, base):
        # サービス名だけの申告では架空のモデル名を補完しない。
        return _held("no_candidates", revision=_revision_of(current, base),
                     roles=_roles_of(base),
                     next_actions=[
                         "ask_user_for_model_name_or_connect_first",
                         "offer_enable_muse",
                         "keep_draft",
                     ])
    recommendation = _call(ctx["selection"].recommend, copy.deepcopy(base))
    rec = _as_dict(recommendation)
    validate = getattr(ctx["selection"], "validate_recommendation", None)
    if callable(validate):
        checked = _ordered_pair(validate, {"profile": copy.deepcopy(base),
                                           "recommend": recommendation})
        if checked is False:
            return _invalid("invalid_recommendation",
                            revision=_revision_of(current, base),
                            roles=_roles_of(base),
                            next_actions=["re_recommend_within_candidates"])
    if isinstance(rec, list) and not rec:
        roles = base.get("roles") or {}
        wants = [r for r in ("design", "implementation", "review")
                 if (roles.get(r) or {}).get("mode") != "manual"
                 or (roles.get(r) or {}).get("target") is None]
        if wants and not base.get("muse_only"):
            return _held("no_eligible_candidates",
                         revision=_revision_of(current, base),
                         roles=_roles_of(base), recommendation=[],
                         next_actions=[
                             "confirm_billing_or_enable_a_candidate",
                             "offer_enable_muse", "keep_draft"])
    return _ok("recommendation", revision=_revision_of(current, base),
               roles=_roles_of(rec, base),
               recommendation=_scrub(rec),
               provisional=bool(
                   (isinstance(rec, dict) and rec.get("provisional"))
                   or (isinstance(rec, list) and any(
                       isinstance(r, dict) and r.get("provisional")
                       for r in rec))),
               next_actions=["show_recommendation_to_user",
                             "apply_only_after_user_adopts"])


def _save_profile(ctx, data, payload, current):
    expected = payload.get("expected_revision")
    if not isinstance(expected, int):
        expected = _revision_of(current)
    if expected is None:
        expected = 0
    saved = _call(ctx["store"].save, copy.deepcopy(data),
                  expected_revision=expected)
    saved_dict = _as_dict(saved)
    if isinstance(saved_dict, dict) and saved_dict:
        return saved_dict
    reloaded = _load_profile(ctx["store"])
    return reloaded if reloaded is not None else data


def _op_apply(ctx, payload):
    current = _load_profile(ctx["store"])
    if payload.get("draft") is True or payload.get("save_draft") is True:
        draft = _profile_from_input(payload)
        if draft is None:
            return _invalid("missing_draft",
                            revision=_revision_of(current),
                            next_actions=["provide_draft_profile"])
        draft = _validate(ctx["profile"], draft, allow_incomplete=True)
        _call(ctx["store"].save_draft, copy.deepcopy(draft))
        return _ok("draft_saved", revision=_revision_of(current),
                   roles=_roles_of(draft), complete=_is_complete(draft),
                   next_actions=["resume_from_draft",
                                 "apply_when_user_confirms"])

    recommendation = payload.get("recommendation")
    if recommendation is not None:
        base = _profile_from_input(payload) or current \
            or _load_draft(ctx["store"])
        if base is None:
            return _held("unconfigured", revision=None,
                         next_actions=["ask_user_which_ai_to_use"])
        base = _validate(ctx["profile"], base, allow_incomplete=True)
        validate = getattr(ctx["selection"], "validate_recommendation", None)
        if callable(validate):
            checked = _ordered_pair(
                validate, {"profile": copy.deepcopy(base),
                           "recommend": recommendation})
            if checked is False:
                return _invalid("invalid_recommendation",
                                revision=_revision_of(current, base),
                                roles=_roles_of(base),
                                next_actions=["keep_current_profile"])
        applied = _ordered_pair(
            ctx["selection"].apply_recommendation,
            {"profile": copy.deepcopy(base), "recommend": recommendation})
        data = _as_dict(applied)
        if not isinstance(data, dict) or not data:
            return _invalid("invalid_recommendation",
                            revision=_revision_of(current, base),
                            roles=_roles_of(base),
                            next_actions=["keep_current_profile"])
    else:
        data = _profile_from_input(payload)
        if data is None:
            return _invalid("missing_profile",
                            revision=_revision_of(current),
                            next_actions=["provide_profile_or_recommendation"])

    data = _validate(ctx["profile"], data, allow_incomplete=False)
    saved = _save_profile(ctx, data, payload, current)
    _invalidate_on_profile_change(ctx, current, saved)
    external = _external_targets(saved)
    return _ok("saved", revision=_revision_of(saved, data),
               roles=_roles_of(saved), profile=_scrub(saved),
               unverified_targets=external,
               next_actions=(["prepare_selected_connections_only"]
                             if external else
                             ["run_stage_when_user_asks"]))


def _connection_id(payload):
    for key in ("connection_id", "connection", "id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _op_prepare(ctx, payload):
    connection_id = _connection_id(payload)
    if not connection_id:
        return _invalid("missing_connection_id",
                        next_actions=["provide_connection_id"])
    current = _load_profile(ctx["store"])
    if current is None:
        return _held("unconfigured", revision=None,
                     next_actions=["ask_user_which_ai_to_use"])
    connections = current.get("connections") or {}
    if connection_id not in connections:
        return _invalid("unknown_connection",
                        revision=_revision_of(current),
                        roles=_roles_of(current),
                        next_actions=["choose_a_selected_connection"])
    connection = connections[connection_id]
    plan = None
    registry = _make_registry(ctx)
    plan_prepare = getattr(registry, "plan_prepare", None) \
        if registry is not None else None
    if callable(plan_prepare):
        try:
            plan = _as_dict(_call(plan_prepare, connection_id,
                                  copy.deepcopy(current)))
        except Exception:
            plan = None  # 未登録アダプターでも汎用の計画表示は返す
    if not plan:
        plan = {
            "connection_id": connection_id,
            "adapter": (connection or {}).get("adapter")
            if isinstance(connection, dict) else None,
            "state": "unverified",
            "steps": [
                "confirm_adapter_support",
                "show_install_source_changes_and_cost_to_user",
                "install_only_after_user_approval",
                "user_authenticates",
                "verify_connection_model_effort_and_billing",
            ],
            "executed": False,
        }
    adapter = (connection or {}).get("adapter") \
        if isinstance(connection, dict) else None
    entry = ctx["discovery"].load_entries(ctx["store"]).get(adapter)
    detection = (ctx["discovery"].sanitized_entry(entry)
                 if isinstance(entry, dict) else
                 {"adapter": adapter, "state": "not_probed",
                  "reason_code": "not_probed"})
    next_actions = ["ask_user_before_install_or_auth",
                    "verify_after_preparation"]
    if detection.get("state") == "not_found":
        # 導入は本人が自分で行う。こちらは計画表示だけ。
        next_actions = ["user_installs_themselves_if_they_want",
                        "detect_again_after_install"]
    elif detection.get("state") in ("unsupported", "untrusted_location"):
        next_actions = ["choose_supported_connection_or_muse"]
    return _held("prepare_plan_only", revision=_revision_of(current),
                 roles=_roles_of(current), connection_id=connection_id,
                 plan=_scrub(plan), detection=detection,
                 next_actions=next_actions)


def _make_registry(ctx):
    if ctx.get("registry") is not None:
        return ctx["registry"]
    registry_cls = getattr(ctx["adapters"], "AdapterRegistry", None)
    if registry_cls is None:
        return None
    try:
        return registry_cls()
    except Exception:
        return None


def _op_verify(ctx, payload):
    connection_id = _connection_id(payload)
    if not connection_id:
        return _invalid("missing_connection_id",
                        next_actions=["provide_connection_id"])
    current = _load_profile(ctx["store"])
    if current is None:
        return _held("unconfigured", revision=None,
                     next_actions=["ask_user_which_ai_to_use"])
    connections = current.get("connections") or {}
    if connection_id not in connections:
        return _invalid("unknown_connection",
                        revision=_revision_of(current),
                        roles=_roles_of(current),
                        next_actions=["choose_a_selected_connection"])
    # 段階2: auth_check 許可がなければ何も起動しない。
    grant = ctx["consent"].find_grant(
        ctx["store"], current, "auth_check", connection_id, now=_now(ctx))
    if grant is None:
        return _held("auth_check_not_approved",
                     revision=_revision_of(current),
                     roles=_roles_of(current), connection_id=connection_id,
                     state="unverified",
                     next_actions=["ask_user_for_auth_check_consent",
                                   "do_not_call_external_ai_yet"])
    adapter = (connections[connection_id] or {}).get("adapter")
    entry = ctx["discovery"].load_entries(ctx["store"]).get(adapter)
    registry = _make_registry(ctx)
    reg_entry = registry.get(adapter) if registry is not None else None
    if reg_entry is not None and getattr(reg_entry, "status_probe", None):
        # 起動前に同一性を照合し直す。違えば changed で許可失効・起動0回。
        if not isinstance(entry, dict) or not entry.get("found"):
            return _held("not_probed", revision=_revision_of(current),
                         roles=_roles_of(current),
                         connection_id=connection_id, state="not_probed",
                         next_actions=["detect_with_local_probe_consent"])
        if not ctx["discovery"].identity_matches(entry):
            _mark_changed(ctx, current, adapter)
            return _held("binary_changed", revision=_revision_of(current),
                         roles=_roles_of(current),
                         connection_id=connection_id, state="changed",
                         next_actions=["detect_again_with_consent",
                                       "do_not_call_external_ai_yet"])
    verify = getattr(registry, "verify", None) if registry is not None else None
    state = "unverified"
    detail = None
    if callable(verify):
        try:
            outcome = _call(verify, connection_id,
                            copy.deepcopy(current),
                            discovery_entry=entry if isinstance(entry, dict)
                            else None)
            detail = _as_dict(outcome)
            if isinstance(detail, dict):
                state = str(detail.get("state")
                            or detail.get("status") or state)
            elif isinstance(detail, str):
                state = detail
        except Exception:
            state = "unverified"
    if isinstance(detail, dict) and isinstance(detail.get("runtime"), dict):
        confirmed = {k: v for k, v in detail["runtime"].items()
                     if v != "unverified"}
        if confirmed:
            _save_runtime(ctx, current, confirmed)
    if state == "ready":
        return _ok("ready", revision=_revision_of(current),
                   roles=_roles_of(current), connection_id=connection_id,
                   state=state, detail=_scrub(detail),
                   next_actions=["ask_user_for_send_consent_before_run"])
    next_actions = ["prepare_selected_connection",
                    "do_not_call_external_ai_yet"]
    if state == "needs_auth":
        # ログインは本人が自分で行う。こちらは表示だけ。
        next_actions = ["user_authenticates_themselves",
                        "verify_again_after_login"]
    return _held(state if state in ("unverified", "needs_install",
                                    "needs_auth", "unsupported",
                                    "limited", "not_probed", "changed")
                 else "unverified",
                 revision=_revision_of(current), roles=_roles_of(current),
                 connection_id=connection_id, state=state,
                 detail=_scrub(detail), next_actions=next_actions)


def _op_plan(ctx, payload):
    current = _load_profile(ctx["store"])
    base = _profile_from_input(payload) or current
    if base is None:
        return _held("unconfigured", revision=None,
                     next_actions=["ask_user_which_ai_to_use"])
    base = _validate(ctx["profile"], base, allow_incomplete=True)
    # ready は入力の自己申告では受け取らない。確認済み状態ファイルだけ。
    runtime = _runtime_map(ctx, base)
    ready = {cid for cid, st in runtime.items() if st == "ready"}
    plan = _call(ctx["profile"].execution_plan, copy.deepcopy(base),
                 ready=ready)
    plan_dict = _as_dict(plan)
    external = _external_targets(base)
    unavailable = plan_dict.get("unavailable") or []
    roles = plan_dict.get("roles") or {}
    complete = all((roles.get(r) or {}).get("target")
                   for r in ("design", "implementation", "review"))
    if complete and not unavailable:
        # 全工程 Muse か、確認済みの外部担当なら計画は成立する。
        # Muse担当の実行自体は run-stage で pending_host になる。
        return _ok("plan_ready", revision=_revision_of(current, base),
                   roles=_roles_of(plan_dict, base), plan=_scrub(plan_dict),
                   next_actions=["run_stage_when_user_asks"])
    reason = "unverified"
    if unavailable:
        first_reason = unavailable[0].get("reason")
        if first_reason and first_reason != "not_ready":
            reason = first_reason
    return _held(reason, revision=_revision_of(current, base),
                 roles=_roles_of(plan_dict, base), plan=_scrub(plan_dict),
                 unverified_targets=[t for t in external if t not in ready],
                 next_actions=["prepare_and_verify_selected_connections"])


def _make_workflow(ctx, profile):
    """ワークフロー。外部実行は send 許可と確認済み状態がそろうまで不可。"""
    workflow_cls = ctx["workflow"].StageWorkflow
    return workflow_cls(
        copy.deepcopy(profile),
        executors=dict(ctx.get("executors") or {}),
        runtime=_runtime_map(ctx, profile),
        host=None, audit=[],
        pending_store=ctx["store"],
        send_approved=_send_approved_set(ctx, profile),
        identity_check=_identity_check(ctx, profile),
        now_fn=lambda: _now(ctx))


def _workflow_outcome(ctx, outcome, current, *, fallback_reason):
    data = _as_dict(outcome)
    if not isinstance(data, dict):
        data = {"output": data}
    status = str(data.get("status") or data.get("state") or "").lower()
    reason = str(data.get("reason_code") or data.get("reason") or "")
    text = json.dumps(data, ensure_ascii=False, default=str)
    revision = _revision_of(data, current)
    roles = _roles_of(data, current)
    if status in ("ok", "completed", "complete", "success", "succeeded",
                  "done") or (data.get("ok") is True):
        return _ok(reason or "completed", revision=revision, roles=roles,
                   result=_scrub(data),
                   next_actions=["continue_to_next_stage"])
    if "unknown_result" in text or status == "unknown_result":
        return _held("unknown_result", revision=revision, roles=roles,
                     result=_scrub(data),
                     next_actions=["reconcile_before_any_resend"])
    if "pending_host" in text or status == "pending_host":
        # pending_host は待ちではなく、Muse が今その工程をやる合図。
        return _held("pending_host", revision=revision, roles=roles,
                     result=_scrub(data),
                     handoff=_scrub(data.get("handoff")),
                     next_actions=data.get("next_actions") or [
                         "muse_performs_stage_now",
                         "resume_with_request_id_and_answer"])
    if status in ("invalid", "rejected", "error") and \
            reason in ("unknown_role", "invalid_override",
                       "candidate_not_allowed"):
        return _invalid(reason, revision=revision, roles=roles,
                        result=_scrub(data),
                        next_actions=["fix_request_and_retry"])
    return _held(reason or fallback_reason, revision=revision, roles=roles,
                 result=_scrub(data),
                 next_actions=["resolve_hold_then_resume"])


def _target_for_role(profile, role, override):
    if isinstance(override, dict) and override.get("target"):
        return override["target"]
    if isinstance(override, str) and override:
        return override
    entry = ((profile or {}).get("roles") or {}).get(role) or {}
    return entry.get("target") if isinstance(entry, dict) else None


def _job_id(payload):
    job_id = payload.get("job_id")
    return str(job_id) if job_id else "job-" + uuid.uuid4().hex[:12]


def _op_run_stage(ctx, payload):
    role = payload.get("role") or payload.get("stage") \
        or payload.get("stage_id")
    if not isinstance(role, str) or not role:
        return _invalid("missing_role", next_actions=["provide_role"])
    current = _load_profile(ctx["store"])
    if current is None:
        return _held("unconfigured", revision=None,
                     next_actions=["ask_user_which_ai_to_use"])
    core = tuple(getattr(ctx["profile"], "CORE_ROLES",
                         ("design", "implementation", "review")))
    known = set(core) | set((current.get("roles") or {}).keys())
    if role not in known:
        return _invalid("unknown_role", revision=_revision_of(current),
                        roles=_roles_of(current),
                        next_actions=["choose_a_known_role"])
    prompt = payload.get("prompt", payload.get("input", ""))
    if not isinstance(prompt, str):
        prompt = json.dumps(prompt, ensure_ascii=False)
    override = payload.get("override")
    target = _target_for_role(current, role, override)
    muse_target = getattr(ctx["profile"], "MUSE_TARGET", "@muse")
    if target is not None and target != muse_target \
            and target not in (current.get("candidates") or {}):
        return _invalid("candidate_not_allowed",
                        revision=_revision_of(current),
                        roles=_roles_of(current), role=role, target=target,
                        next_actions=["choose_a_candidate_or_muse"])
    job_id = _job_id(payload)
    try:
        workflow = _make_workflow(ctx, current)
        outcome = _call(workflow.run_stage, role, prompt,
                        job_id=job_id, override=override,
                        diff_id=payload.get("diff_id") or "",
                        stage_id=payload.get("stage_id") or role,
                        input_digest=payload.get("input_digest") or "")
    except Exception:
        # ワークフロー側で保留を表現できない場合も、外部実行はせず保留する。
        outcome = None
    if outcome is not None:
        result, code = _workflow_outcome(
            ctx, outcome, current,
            fallback_reason="pending_host" if target == muse_target
            else "executor_unregistered")
        result.setdefault("job_id", job_id)
        result.setdefault("role", role)
        # 実行器が注入されていない入口で外部成功はあり得ない (防御)。
        if code == EXIT_OK and target != muse_target \
                and not ctx.get("executors"):
            return _held("executor_unregistered",
                         revision=_revision_of(current),
                         roles=_roles_of(current), role=role,
                         target=target, job_id=job_id,
                         next_actions=["do_not_treat_as_completed"])
        return result, code
    if target == muse_target:
        return _held("pending_host", revision=_revision_of(current),
                     roles=_roles_of(current), role=role, target=target,
                     job_id=job_id,
                     next_actions=["muse_performs_stage_now",
                                   "resume_with_request_id_and_answer"])
    return _held("executor_unregistered", revision=_revision_of(current),
                 roles=_roles_of(current), role=role, target=target,
                 job_id=job_id,
                 next_actions=["prepare_and_verify_connection",
                               "do_not_call_external_ai_yet"])


def _op_resume(ctx, payload):
    current = _load_profile(ctx["store"])
    if current is None:
        return _held("unconfigured", revision=None,
                     next_actions=["ask_user_which_ai_to_use"])
    host_result = None
    for key in ("host_result", "result", "answer", "output", "host_output"):
        if payload.get(key) is not None:
            host_result = payload[key]
            break
    if host_result is None:
        # 結果が無ければ、保留中の工程の再確認として run-stage に寄せる。
        if payload.get("role"):
            return _op_run_stage(ctx, payload)
        return _held("pending_host", revision=_revision_of(current),
                     roles=_roles_of(current),
                     job_id=payload.get("job_id"),
                     next_actions=["provide_host_result_to_resume"])
    answer = host_result
    request_id = payload.get("request_id")
    if isinstance(host_result, dict):
        answer = (host_result.get("answer") or host_result.get("output")
                  or host_result.get("text") or "")
        request_id = request_id or host_result.get("request_id")
    if not isinstance(answer, str):
        answer = json.dumps(answer, ensure_ascii=False)
    workflow = _make_workflow(ctx, current)
    resume = getattr(workflow, "resume_host_result", None)
    if not callable(resume):
        return _held("pending_host", revision=_revision_of(current),
                     roles=_roles_of(current),
                     next_actions=["host_result_cannot_be_resumed_here"])
    role = payload.get("role") or payload.get("stage_id")
    # 保留記録が永続化されている場合は request_id と回答だけで再開できる。
    # 記録が無い旧方式 (プロンプト再送) も互換のため受け付ける。
    persisted = ((ctx["store"].load_pending() or {}).get("requests") or {})
    if role and payload.get("prompt") is not None \
            and str(request_id) not in persisted:
        recreated = _call(
            workflow.run_stage, role, str(payload["prompt"]),
            job_id=_job_id(payload), override=payload.get("override"),
            diff_id=payload.get("diff_id") or "",
            stage_id=payload.get("stage_id") or role,
            input_digest=payload.get("input_digest") or "")
        recreated = _as_dict(recreated)
        if isinstance(recreated, dict):
            request = recreated.get("request") or {}
            if isinstance(request, dict) and request.get("request_id"):
                if request_id and request_id != request["request_id"]:
                    return _held("request_mismatch",
                                 revision=_revision_of(current),
                                 roles=_roles_of(current),
                                 job_id=payload.get("job_id"),
                                 next_actions=["use_the_original_request"])
                request_id = request["request_id"]
    if not request_id:
        return _held("pending_host", revision=_revision_of(current),
                     roles=_roles_of(current),
                     job_id=payload.get("job_id"),
                     next_actions=["provide_request_id_and_answer"])
    outcome = _call(resume, str(request_id), answer,
                    job_id=payload.get("job_id"),
                    stage_id=payload.get("stage_id") or role,
                    input_digest=payload.get("input_digest"))
    return _workflow_outcome(ctx, outcome, current,
                             fallback_reason="pending_host")


def _op_export(ctx, payload):
    current = _load_profile(ctx["store"])
    if current is None:
        return _held("unconfigured", revision=None,
                     next_actions=["ask_user_which_ai_to_use"])
    export = getattr(ctx["store"], "export_profile", None)
    exported = None
    if callable(export):
        exported = _as_dict(_call(export, copy.deepcopy(current),
                                  profile=copy.deepcopy(current)))
    if not isinstance(exported, dict) or not exported:
        exported = copy.deepcopy(current)
    exported = _scrub(exported)
    # 持ち出しでは従量課金を無効に戻し、確認済み・承認状態を持ち出さない。
    exported["allow_metered"] = False
    exported = _strip_self_declared(exported)
    return _ok("exported", revision=_revision_of(current),
               roles=_roles_of(exported), export=exported,
               next_actions=["store_export_where_user_chooses",
                             "reverify_connections_after_import"])


def _op_import(ctx, payload):
    current = _load_profile(ctx["store"])
    data = _profile_from_input(payload)
    if data is None:
        return _invalid("missing_profile", revision=_revision_of(current),
                        next_actions=["provide_exported_profile"])
    data = _strip_self_declared(data)
    if isinstance(data, dict):
        data["allow_metered"] = False  # 復元時の従量課金は無効に戻す
    validated = _validate(ctx["profile"], data, allow_incomplete=False)
    validated["allow_metered"] = False
    diff = _diff_roles(current, validated)
    if payload.get("preview_only") is True or payload.get("dry_run") is True:
        return _ok("import_preview", revision=_revision_of(current),
                   roles=_roles_of(validated), diff=diff,
                   profile=_scrub(validated),
                   next_actions=["import_when_user_confirms"])
    imported = None
    import_fn = getattr(ctx["store"], "import_profile", None)
    if callable(import_fn):
        imported = _as_dict(_call(import_fn, copy.deepcopy(validated),
                                  expected_revision=payload.get(
                                      "expected_revision")))
    after = _load_profile(ctx["store"])
    if isinstance(imported, dict) and imported:
        imported["allow_metered"] = False
        if after is None or _roles_of(after) != _roles_of(imported) \
                or after.get("allow_metered"):
            # import_profile が保存までしない実装なら、ここで保存する。
            saved = _save_profile(ctx, imported, payload, current)
        else:
            saved = after
    else:
        saved = _save_profile(ctx, validated, payload, current)
        ctx["store"].clear_local_state()
    return _ok("imported", revision=_revision_of(saved),
               roles=_roles_of(saved), diff=diff,
               profile=_scrub(saved),
               unverified_targets=_external_targets(saved),
               next_actions=["prepare_and_verify_selected_connections",
                             "metered_billing_stays_off"])


def _op_detect(ctx, payload):
    """段階1: local_probe 許可のある選んだ系統だけ存在確認する。"""
    profile = _saved_or_draft(ctx)
    if profile is None:
        return _held("unconfigured", revision=None,
                     choices=_choices(ctx, None),
                     detection=_detection_block(ctx, None),
                     next_actions=["ask_user_which_ai_to_use"])
    selected = ctx["discovery"].selected_families(profile)
    known_selected = [f for f in selected if f != "other"]
    if not known_selected:
        return _held("nothing_selected", revision=_revision_of(profile),
                     roles=_roles_of(profile),
                     detection=_detection_block(ctx, profile),
                     next_actions=["ask_user_which_ai_to_use"])
    consent = ctx["consent"]
    grants = [g for g in consent.valid_grants(
        ctx["store"], profile, now=_now(ctx), kind="local_probe")
        if set(g.get("targets") or ()) & set(known_selected)]
    if not grants:
        # 許可なしでは which も stat もしない。ファイルも作らない。
        return _held("probe_not_approved", revision=_revision_of(profile),
                     roles=_roles_of(profile),
                     detection=_detection_block(ctx, profile),
                     next_actions=["ask_user_for_local_probe_consent"])
    grant = grants[0]
    registry = _make_registry(ctx)
    registered = registry.ids() if registry is not None else []
    saved = ctx["discovery"].detect_clis(
        ctx["store"], profile,
        consent_targets=grant.get("targets") or (),
        consent_id=grant.get("id"), root=ctx["root"],
        path_env=ctx.get("path_env"), registered_adapters=registered,
        now=_now(ctx))
    consent.consume_grant(ctx["store"], grant["id"])  # 1回限り
    entries = {aid: ctx["discovery"].sanitized_entry(e)
               for aid, e in saved["entries"].items()}
    found = [e for e in entries.values() if e.get("found")]
    return _ok("detected" if found else "not_found",
               revision=_revision_of(profile), roles=_roles_of(profile),
               detection={"state": "detected" if found else "not_found",
                          "selected_families": selected,
                          "entries": entries},
               choices=_choices(ctx, profile),
               next_actions=[
                   "ask_user_whether_to_use_detected_cli",
                   "ask_billing_and_model_name_do_not_guess",
                   "apply_only_after_user_decides"])


def _op_consent(ctx, payload):
    """許可の照会・取り消し。付与は argv (--host-consent) 経由のみ。"""
    profile = _saved_or_draft(ctx)
    revoke = payload.get("revoke")
    revoked = 0
    if isinstance(revoke, list) and revoke:
        revoked = ctx["consent"].revoke_consent(ctx["store"], revoke)
    grants = ctx["consent"].valid_grants(
        ctx["store"], profile or {}, now=_now(ctx))
    return _ok("consent", revision=_revision_of(profile),
               roles=_roles_of(profile), revoked=revoked,
               grants=ctx["consent"].public_grants(grants),
               next_actions=["grant_only_via_host_consent_argv"])


_HANDLERS = {
    "show": _op_show,
    "preview": _op_preview,
    "recommend": _op_recommend,
    "apply": _op_apply,
    "prepare": _op_prepare,
    "verify": _op_verify,
    "plan": _op_plan,
    "run-stage": _op_run_stage,
    "resume": _op_resume,
    "export": _op_export,
    "import": _op_import,
    "detect": _op_detect,
    "consent": _op_consent,
}


def run_operation(operation, payload, *, root=".", scope="default",
                  host_consent=None, registry=None, executors=None,
                  runtime=None, now=None, path_env=None):
    """Python関数からも呼べる入口。(結果dict, 終了コード) を返す。

    ``host_consent`` はホストが本人の発言を受けて組み立てる argv 相当
    (``kind:target,...`` のリスト)。stdin JSON の自己申告では許可は
    生まれない。``registry`` / ``executors`` / ``runtime`` は実接続を
    持つホスト環境からの注入用で、既定は未登録・未確認。
    """
    if operation not in _HANDLERS:
        return _invalid("unknown_operation",
                        next_actions=["choose_a_known_operation"])
    if not isinstance(payload, dict):
        return _invalid("invalid_input",
                        next_actions=["send_a_json_object"])
    payload = _strip_self_declared(copy.deepcopy(payload))
    try:
        (profile_mod, selection_mod, adapters_mod, workflow_mod,
         consent_mod, discovery_mod) = _load_modules()
    except _Unavailable:
        return _result("error", "implementation_unavailable", EXIT_INTERNAL,
                       next_actions=["check_model_selection_installation"])
    ctx = {"profile": profile_mod, "selection": selection_mod,
           "adapters": adapters_mod, "workflow": workflow_mod,
           "consent": consent_mod, "discovery": discovery_mod,
           "root": root, "scope": scope, "registry": registry,
           "executors": executors, "runtime": runtime, "now": now,
           "path_env": path_env}
    try:
        ctx["store"] = _store(profile_mod, root, scope)
    except Exception as exc:
        if isinstance(exc, getattr(profile_mod, "ProfileError", ())):
            return _invalid("invalid_scope",
                            next_actions=["use_a_valid_scope"])
        return _result("error", "internal_error", EXIT_INTERNAL,
                       next_actions=["check_model_selection_installation"])
    try:
        if host_consent:
            try:
                _grant_host_consent(ctx, host_consent)
            except ValueError:
                return _invalid(
                    "invalid_host_consent",
                    next_actions=["grant_only_selected_families_or_"
                                  "saved_connections"])
        return _HANDLERS[operation](ctx, payload)
    except Exception as exc:
        conflict = getattr(profile_mod, "RevisionConflict", None)
        if conflict is not None and isinstance(exc, conflict):
            current = None
            try:
                current = _load_profile(ctx["store"])
            except Exception:
                current = None
            return _result("conflict", "revision_conflict", EXIT_CONFLICT,
                           revision=_revision_of(current),
                           roles=_roles_of(current),
                           next_actions=["reload_and_show_diff",
                                         "reapply_on_latest_revision"])
        unknown = getattr(adapters_mod, "UnknownResultError", None)
        if unknown is not None and isinstance(exc, unknown):
            return _held("unknown_result",
                         next_actions=["reconcile_before_any_resend"])
        unavailable = getattr(adapters_mod, "DefinitiveUnavailable", None)
        if unavailable is not None and isinstance(exc, unavailable):
            return _held("unavailable",
                         next_actions=["follow_on_unavailable_rule"])
        profile_error = getattr(profile_mod, "ProfileError", None)
        if profile_error is not None and isinstance(exc, profile_error):
            # 保存済みファイルの破損などは上書きせず保留、入力不正は2。
            if operation in ("apply", "import", "preview", "recommend"):
                return _invalid("invalid_profile",
                                next_actions=["fix_profile_and_retry",
                                              "keep_current_profile"])
            return _held("profile_unavailable",
                         next_actions=["keep_original_file",
                                       "show_recovery_steps_to_user"])
        if isinstance(exc, (ValueError, TypeError, KeyError)):
            return _invalid("invalid_input",
                            next_actions=["fix_input_and_retry"])
        return _result("error", "internal_error", EXIT_INTERNAL,
                       next_actions=["check_model_selection_installation"])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="モデル選択（Museが会話から呼ぶ入口）")
    parser.add_argument("operation", choices=OPERATIONS)
    parser.add_argument("--json", action="store_true",
                        help="JSON入出力（標準入力→標準出力に1件）")
    parser.add_argument("--root", default=".",
                        help="作業ルート（private/ai/<scope>/ の親）")
    parser.add_argument("--scope", default="default",
                        help="ユーザー識別子（信頼できるホストが決める）")
    parser.add_argument(
        "--host-consent", action="append", default=[],
        metavar="KIND:TARGETS",
        help="本人の明示許可 (local_probe:<系統> / auth_check:<接続> / "
             "send:<接続>)。ホストが本人の発言を受けて付ける")
    args = parser.parse_args(argv)

    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    if raw.strip():
        try:
            payload = json.loads(raw)
        except ValueError:
            result, code = _invalid(
                "invalid_json", next_actions=["send_a_json_object"])
            print(json.dumps(result, ensure_ascii=False))
            return code
    else:
        payload = {}
    if not isinstance(payload, dict):
        result, code = _invalid("invalid_input",
                                next_actions=["send_a_json_object"])
        print(json.dumps(result, ensure_ascii=False))
        return code
    result, code = run_operation(args.operation, payload,
                                 root=args.root, scope=args.scope,
                                 host_consent=args.host_consent)
    result = {"operation": args.operation, "scope": args.scope, **result}
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
