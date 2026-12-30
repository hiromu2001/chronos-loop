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
- run-stage は外部担当をコード上で保留する (実行器の注入の有無にかかわらず
  実行0回。reason_code=external_execution_held)。@muse 担当は pending_host
  として保留する。外部実行の解禁は公開版では行わない。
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
import hashlib
import inspect
import json
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_large.safety import exthold  # noqa: E402  (公開版は外部実行を保留)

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
    "authorization", "cookie", "session", "auth_session", "private_key",
}

_PUBLIC_VERIFY_KEYS = frozenset({
    "connection_id", "adapter", "status", "state", "reason_code",
    "verified", "candidates", "runtime", "supported_efforts",
})


def _public_verify_detail(detail):
    """verify の応答から公開可能な確認結果フィールドだけを抽出する (P0-03)。"""
    if not isinstance(detail, dict):
        return None
    out = {}
    for k, v in detail.items():
        if k not in _PUBLIC_VERIFY_KEYS:
            continue
        if k in ("candidates", "runtime") and isinstance(v, dict):
            out[k] = {
                str(cid): (st if isinstance(st, str)
                           else (st.get("status") if isinstance(st, dict)
                                 and isinstance(st.get("status"), str)
                                 else "unverified"))
                for cid, st in v.items()
            }
        else:
            out[k] = _scrub(v)
    return out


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


def _profile_digest(profile):
    """保存済みプロファイルの内容の指紋。推奨の生成元を適用時に照合する (受入14)。"""
    if not isinstance(profile, dict):
        return ""
    text = json.dumps(profile, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


def _candidate_binding(ctx, profile, cand_id):
    """確認済み状態の束縛情報: 接続・モデル・思考量・課金経路・実行ファイル・VM世代。

    どれかが変わると以前の確認済み状態は使えない (P0-03)。"""
    cand = ((profile or {}).get("candidates") or {}).get(cand_id) or {}
    conn_id = cand.get("connection")
    conn = ((profile or {}).get("connections") or {}).get(conn_id) or {}
    adapter = conn.get("adapter")
    entry = ctx["discovery"].load_entries(ctx["store"]).get(adapter) \
        if adapter else None
    efforts = set()
    for cfg in ((profile or {}).get("roles") or {}).values():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("target") == cand_id and cfg.get("effort") is not None:
            efforts.add(str(cfg["effort"]))
        for alt in cfg.get("alternatives") or ():
            if isinstance(alt, dict) and alt.get("target") == cand_id \
                    and alt.get("effort") is not None:
                efforts.add(str(alt["effort"]))
    vm_fn = getattr(ctx["store"], "vm_generation", None)
    return {"connection": conn_id, "adapter": adapter,
            "billing": conn.get("billing"), "model": cand.get("model"),
            "efforts": sorted(efforts),
            "sha256": (entry or {}).get("sha256") if isinstance(entry, dict)
            else None,
            "vm_generation": vm_fn() if callable(vm_fn) else 0,
            "scope": str(ctx.get("scope") or "")}


# 確認済み状態の有効期限 (P0-03)。期限後は再確認が必要。
READY_TTL_SECONDS = 6 * 60 * 60


def _current_auth_session(ctx, cand_id, conn_id):
    """現在の認証セッション識別子を取得 (無ければ None)。"""
    provider = ctx.get("auth_session_provider")
    if callable(provider):
        try:
            val = provider(conn_id, cand_id)
            return str(val) if isinstance(val, str) and val else None
        except Exception:
            return None
    store = ctx.get("store")
    loader = getattr(store, "load_auth_session", None)
    if callable(loader):
        try:
            val = loader(conn_id)
            return str(val) if isinstance(val, str) and val else None
        except Exception:
            return None
    return None


def _binding_still_valid(recorded, current, now=None, *,
                         current_auth_session=None):
    """記録時の束縛が今も有効か。思考量は確認時の集合に含まれるものだけ有効。

    期限 (expires_at) が無い・過ぎた記録は無効 (確認の失効。P0-03)。
    auth_session が記録されている場合は、現在セッションとの一致も必須。"""
    if not isinstance(recorded, dict):
        return False
    expires = recorded.get("expires_at")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        return False
    if now is not None and float(now) > float(expires):
        return False
    for key in ("connection", "adapter", "billing", "model", "sha256",
                "vm_generation", "scope"):
        if recorded.get(key) != current.get(key):
            return False
    rec_session = recorded.get("auth_session") or ""
    if rec_session:
        if not current_auth_session or str(current_auth_session) != str(rec_session):
            return False
    return set(current.get("efforts") or ()) <= set(recorded.get("efforts") or ())


def _runtime_map(ctx, profile):
    """確認済み状態 (候補ID→状態)。入力の自己申告は使わない。

    接続・モデル・思考量・課金経路・実行ファイル・VM世代のどれかが確認時と
    変わった候補の状態は無効として落とす。束縛情報の無い記録 (旧形式) は
    ready として使わない。
    """
    if ctx.get("runtime") is not None:
        return dict(ctx["runtime"])
    raw = ctx["store"].load_runtime() or {}
    candidates = raw.get("candidates")
    if not isinstance(candidates, dict):
        # 旧形式 (候補ID→状態の平坦な辞書) も読む
        candidates = {k: v for k, v in raw.items() if isinstance(v, str)}
        bindings = {}
    else:
        bindings = raw.get("bindings") or {}
    out = {}
    for cand_id, status in candidates.items():
        if status == "ready":
            current = _candidate_binding(ctx, profile, cand_id)
            rec_b = bindings.get(cand_id)
            conn_id = current.get("connection")
            cur_sess = _current_auth_session(ctx, cand_id, conn_id) \
                if isinstance(rec_b, dict) and rec_b.get("auth_session") else None
            if not _binding_still_valid(rec_b, current, now=_now(ctx),
                                        current_auth_session=cur_sess):
                continue
        out[str(cand_id)] = status
    return out


def _save_runtime(ctx, profile, updates, *, start_bindings=None,
                  auth_sessions=None, start_rev=None, start_vm_gen=None):
    """確認状態を保存する。ready にする候補は、確認開始時の束縛情報を記録する。

    ready 以外 (unverified 等) を書いた候補は、以前の ready を必ず上書きする。
    start_bindings (確認開始時の束縛) を渡した場合、排他的な更新の中で正本
    設定・VM世代・現在の束縛と照合し、一致しない候補は ready にしない (確認中
    に実行ファイル・VM世代・設定が変わった結果を保存時の再計算で新しい状態へ
    結び付けない。P0-03)。"""
    now = float(_now(ctx))
    start_bindings = start_bindings or {}
    auth_sessions = auth_sessions or {}
    store = ctx["store"]
    aborted = {"reason": ""}

    def write(raw):
        if start_vm_gen is not None:
            vm_fn = getattr(store, "vm_generation", None)
            if (vm_fn() if callable(vm_fn) else 0) != start_vm_gen:
                aborted["reason"] = "vm_generation_changed"
                return
        if start_rev is not None:
            live = _load_profile(store)
            if live is None or _revision_of(live) != start_rev:
                aborted["reason"] = "revision_changed"
                return
        candidates = raw.get("candidates")
        if not isinstance(candidates, dict):
            candidates = {k: v for k, v in raw.items() if isinstance(v, str)}
        bindings = raw.get("bindings")
        bindings = dict(bindings) if isinstance(bindings, dict) else {}
        for cand_id, status in updates.items():
            if status == "ready":
                current = _candidate_binding(ctx, profile, cand_id)
                started = start_bindings.get(cand_id)
                if started is not None and not _binding_still_valid(
                        dict(started, expires_at=now + 1), current):
                    # 確認中に対象が変わった: ready にせず再確認を要求する
                    candidates[cand_id] = "unverified"
                    bindings.pop(cand_id, None)
                    continue
                candidates[cand_id] = "ready"
                bindings[cand_id] = dict(
                    started if started is not None else current,
                    verified_at=now, expires_at=now + READY_TTL_SECONDS,
                    auth_session=str(auth_sessions.get(cand_id) or ""))
            else:
                candidates[cand_id] = status
                bindings.pop(cand_id, None)
        raw.clear()
        raw.update({"candidates": candidates, "bindings": bindings})

    update = getattr(store, "update_runtime", None)
    if callable(update):
        update(write)
        return aborted["reason"]
    raw = store.load_runtime() or {}
    write(raw)
    if not aborted["reason"]:
        store.save_runtime(raw)
    return aborted["reason"]


def _reset_connection_runtime(ctx, profile, connection_id, status):
    """接続の確認が取れなくなったら、その接続の候補の ready を残さない。"""
    cands = [cid for cid, c in ((profile or {}).get("candidates") or {}).items()
             if isinstance(c, dict) and c.get("connection") == connection_id]
    if cands:
        _save_runtime(ctx, profile, {cid: status for cid in cands})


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
               # 推奨の生成元は、実際に推奨生成に使った正規化済み入力 (base) と
               # 保存済み設定の両方に固定する (受入14)。
               recommendation_source={
                   "revision": (_revision_of(current)
                                if current is not None else None),
                   "digest": _profile_digest(current),
                   "base_digest": _profile_digest(base)},
               provisional=bool(
                   (isinstance(rec, dict) and rec.get("provisional"))
                   or (isinstance(rec, list) and any(
                       isinstance(r, dict) and r.get("provisional")
                       for r in rec))),
               next_actions=["show_recommendation_to_user",
                             "apply_only_after_user_adopts"])


def _revision_conflict(ctx, message):
    conflict = getattr(ctx["profile"], "RevisionConflict", ValueError)
    return conflict(message)


def _check_base_revision(ctx, current, data, payload):
    """既存設定の変更は、元にした版 (expected_revision) を必須とする (P0-14)。

    省略・不一致・古いプロファイル (入力側の revision が現在と違う) は
    終了コード4で拒否する。現在版を黙って採用して手動固定を上書きしない。"""
    if current is None:
        return
    expected = payload.get("expected_revision")
    current_rev = _revision_of(current)
    if isinstance(expected, bool) or not isinstance(expected, int):
        raise _revision_conflict(
            ctx, "expected_revision が必須: 既存設定の変更には元にした版が要る")
    if expected != current_rev:
        raise _revision_conflict(
            ctx, f"revision 競合: expected={expected} current={current_rev}")


def _save_profile(ctx, data, payload, current):
    expected = payload.get("expected_revision")
    if not isinstance(expected, int) or isinstance(expected, bool):
        expected = _revision_of(current) if current is None else None
        if expected is None and current is not None:
            raise _revision_conflict(ctx, "expected_revision が必須")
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
        existing_draft = _load_draft(ctx["store"])
        expected = payload.get("expected_revision")
        if existing_draft is not None and (
                isinstance(expected, bool) or not isinstance(expected, int)):
            raise _revision_conflict(
                ctx, "expected_revision が必須: 既存下書きの更新は元にした版が要る")
        _call(ctx["store"].save_draft, copy.deepcopy(draft),
              expected_revision=expected)
        return _ok("draft_saved", revision=_revision_of(current),
                   roles=_roles_of(draft), complete=_is_complete(draft),
                   next_actions=["resume_from_draft",
                                 "apply_when_user_confirms"])

    recommendation = payload.get("recommendation")
    if recommendation is not None:
        supplied = _profile_from_input(payload)
        base = supplied or current or _load_draft(ctx["store"])
        if base is None:
            return _held("unconfigured", revision=None,
                         next_actions=["ask_user_which_ai_to_use"])
        if current is not None and isinstance(supplied, dict):
            # 推奨の元になったプロファイルが現在の版と違えば (古い入力・古い
            # 下書き由来) 手動固定を上書きし得るので拒否する (終了コード4)。
            incoming = supplied.get("revision")
            if isinstance(incoming, bool) or not isinstance(incoming, int) \
                    or incoming != _revision_of(current):
                raise _revision_conflict(
                    ctx, "推奨の元になった版が現在の設定と一致しない")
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
        src = payload.get("recommendation_source")
        if current is not None:
            # 推奨を作った時点の保存済み設定と、いま適用する設定が同じことを要求する。
            # 最新の expected_revision を渡すだけでは、古い推奨を現在の版へ通せてしまう。
            if (not isinstance(src, dict)
                    or isinstance(src.get("revision"), bool)
                    or src.get("revision") != _revision_of(current)
                    or src.get("digest") != _profile_digest(current)):
                raise _revision_conflict(
                    ctx, "推奨の生成元 (recommendation_source) が現在の設定と一致しない")
        # 推奨の適用では、推奨の生成元入力の指紋 (base_digest) を必須とする。
        # 指紋の省略で、別の入力・古い下書きから作った推奨を通さない (受入14)。
        if not isinstance(src, dict) or not src.get("base_digest"):
            raise _revision_conflict(
                ctx, "推奨の生成元入力の指紋 (base_digest) が必須")
        if src.get("base_digest") != _profile_digest(base):
            raise _revision_conflict(
                ctx, "推奨の生成元入力 (base_digest) が現在の入力/下書きと一致しない")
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

    _check_base_revision(ctx, current, data, payload)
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
    # 確認開始時の VM 世代・設定版を記録し、保存直前に一致を再確認する (P0-03)。
    vm_gen_fn = getattr(ctx["store"], "vm_generation", None)
    start_vm_gen = vm_gen_fn() if callable(vm_gen_fn) else 0
    start_rev = _revision_of(current)
    conn_candidates = [cid for cid, c in (current.get("candidates") or {}).items()
                       if isinstance(c, dict)
                       and c.get("connection") == connection_id]
    start_bindings = {cid: _candidate_binding(ctx, current, cid)
                      for cid in conn_candidates}
    adapter = (connections[connection_id] or {}).get("adapter")
    entry = ctx["discovery"].load_entries(ctx["store"]).get(adapter)
    registry = _make_registry(ctx)
    if registry is not None and exthold.external_held() \
            and registry.get(adapter) is not None:
        # 公開版は外部接続の起動・状態確認をコード上で保留する (Astra第5回 C-1)。
        # 登録簿が注入されていても、アダプターの状態確認・実行器を0回しか呼ばない。
        return _held(exthold.HOLD_REASON, revision=_revision_of(current),
                     roles=_roles_of(current), connection_id=connection_id,
                     state="unverified",
                     next_actions=["external_execution_is_held_in_this_release",
                                   "do_not_call_external_ai_yet"])
    reg_entry = registry.get(adapter) if registry is not None else None
    if reg_entry is not None and getattr(reg_entry, "status_probe", None):
        # 起動前に同一性を照合し直す。違えば changed で許可失効・起動0回。
        if not isinstance(entry, dict) or not entry.get("found"):
            _reset_connection_runtime(ctx, current, connection_id, "not_probed")
            return _held("not_probed", revision=_revision_of(current),
                         roles=_roles_of(current),
                         connection_id=connection_id, state="not_probed",
                         next_actions=["detect_with_local_probe_consent"])
        if not ctx["discovery"].identity_matches(entry):
            _mark_changed(ctx, current, adapter)
            _reset_connection_runtime(ctx, current, connection_id, "changed")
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
    # 再確認の結果は ready 以外 (unverified 等) も必ず書く。以前の ready を
    # 残さない (再確認が取れなかったのに ready のまま、を防ぐ)。
    # 確認開始時と VM 世代・設定版が変わっていたら保存しない (P0-03)。
    after_vm_gen = vm_gen_fn() if callable(vm_gen_fn) else 0
    after_profile = _load_profile(ctx["store"])
    if after_vm_gen != start_vm_gen:
        return _held("vm_generation_changed",
                     revision=_revision_of(after_profile, current),
                     roles=_roles_of(after_profile, current),
                     connection_id=connection_id, state="unverified",
                     next_actions=["verify_again_after_import"])
    if after_profile is None or _revision_of(after_profile) != start_rev:
        return _held("revision_changed",
                     revision=_revision_of(after_profile, current),
                     roles=_roles_of(after_profile, current),
                     connection_id=connection_id, state="unverified",
                     next_actions=["verify_again_after_config_change"])
    updates = {}
    auth_sessions = {}
    if isinstance(detail, dict) and isinstance(detail.get("runtime"), dict):
        conn_cands = set(conn_candidates)
        for k, v in detail["runtime"].items():
            if str(k) not in conn_cands:
                continue
            # 候補固有の応答だけを使う。ready は接続の確認も ready のときに
            # 限り、文字列 "ready" のものだけ。不正な型・欠落は ready にしない。
            if type(v) is str and v:
                updates[str(k)] = "unverified" if (
                    v == "ready" and state != "ready") else v
            elif isinstance(v, dict) and type(v.get("status")) is str:
                st = v["status"]
                updates[str(k)] = "unverified" if (
                    st == "ready" and state != "ready") else st
                if isinstance(v.get("auth_session"), str):
                    auth_sessions[str(k)] = v["auth_session"]
            else:
                updates[str(k)] = "unverified"
    session = detail.get("auth_session") if isinstance(detail, dict) else None
    for cid in conn_candidates:
        # 接続単位の ready を候補へ配布しない: 候補固有の ready が無い候補は
        # unverified (P0-03)。
        updates.setdefault(cid, state if state != "ready" else "unverified")
        if isinstance(session, str):
            auth_sessions.setdefault(cid, session)
    if updates and (any(v != "unverified" for v in updates.values())
                    or ctx["store"].load_runtime() is not None):
        # 記録が無く、全て unverified なら何も作らない (副作用なし)。
        # 記録がある場合は以前の ready を unverified で上書きする。
        # 正本設定版・VM世代は排他更新の中で再照合する (P0-03)。
        aborted = _save_runtime(
            ctx, current, updates, start_bindings=start_bindings,
            auth_sessions=auth_sessions, start_rev=start_rev,
            start_vm_gen=start_vm_gen)
        if aborted:
            return _held(aborted,
                         revision=_revision_of(_load_profile(ctx["store"]), current),
                         roles=_roles_of(current),
                         connection_id=connection_id, state="unverified",
                         next_actions=["verify_again_after_change"])
    pub_detail = _public_verify_detail(detail)
    if state == "ready":
        return _ok("ready", revision=_revision_of(current),
                   roles=_roles_of(current), connection_id=connection_id,
                   state=state, detail=pub_detail,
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
                 detail=pub_detail, next_actions=next_actions)


def _op_plan(ctx, payload):
    current = _load_profile(ctx["store"])
    base = _profile_from_input(payload) or current
    if base is None:
        return _held("unconfigured", revision=None,
                     next_actions=["ask_user_which_ai_to_use"])
    base = _validate(ctx["profile"], base, allow_incomplete=True)
    # 実装の実担当履歴 (ジョブ単位で保存) があれば、計画も実行と同じ履歴で
    # 独立審査を判定する (T20〜T21: 計画と実行の判定を一致させる)。
    # ジョブ別の担当変更は、準備完了 (ready) の集合を作る前に有効設定へ反映する。
    plan_kwargs = {}
    job_id = payload.get("job_id")
    if job_id:
        try:
            pending = ctx["store"].load_pending() or {}
        except Exception:
            # 保留記録を読めないとき空辞書へ変換せず保留する (T20/T21)
            return _held("pending_state_unreadable",
                         revision=_revision_of(current, base),
                         roles=_roles_of(base),
                         next_actions=["inspect_pending_store"])
        # ジョブ別の今回限り変更も、実行と同じ関数で有効設定へ反映する
        # (計画が準備完了でも実行で独立性違反になる食い違いを防ぐ)。
        base, actual = ctx["profile"].effective_job_profile(
            base, pending, job_id)
        if actual:
            plan_kwargs["actual_implementation"] = str(actual)
    # ready は入力の自己申告では受け取らない。確認済み状態ファイルだけ。
    # 担当変更を反映した有効設定に対して作る (実行側と同じ入力)。
    runtime = _runtime_map(ctx, base)
    ready = {cid for cid, st in runtime.items() if st == "ready"}
    plan = _call(ctx["profile"].execution_plan, copy.deepcopy(base),
                 ready=ready, **plan_kwargs)
    plan_dict = _as_dict(plan)
    external = _external_targets(base)
    unavailable = list(plan_dict.get("unavailable") or [])
    roles = plan_dict.get("roles") or {}
    # 確認済みの対応思考量を計画でも照合する (実行側 _effort_supported と同じ
    # 規則)。実行で止まる思考量を、計画で準備完了にしない (T20/T21)。
    supported = _supported_efforts_map(ctx)
    muse_target = getattr(ctx["profile"], "MUSE_TARGET", "@muse")
    for role_name, entry in roles.items():
        target = (entry or {}).get("target")
        if not target or target == muse_target \
                or any(u.get("role") == role_name for u in unavailable):
            continue
        cand = (base.get("candidates") or {}).get(target)
        conn_id = cand.get("connection") if isinstance(cand, dict) else None
        conn = (base.get("connections") or {}).get(conn_id) or {}
        adapter = conn.get("adapter") if isinstance(conn, dict) else None
        allowed = supported.get(conn_id)
        if allowed is None and adapter:
            allowed = supported.get(str(adapter))
        effort = (entry or {}).get("effort")
        if allowed is None or (effort is not None
                               and str(effort) not in {str(e) for e in allowed}):
            unavailable.append({"role": role_name, "target": target,
                                "reason": "unsupported_effort"})
    if unavailable:
        plan_dict = dict(plan_dict, unavailable=unavailable)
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


def _journal_for(ctx):
    """送信前の操作ジャーナル (VM内・git管理外)。import でも消さない。"""
    from agent_large.airoute.journal import OperationJournal
    store = ctx["store"]
    directory = getattr(store, "dir", None)
    if directory is None:
        return None
    return OperationJournal(Path(directory) / "operation-journal.local.json",
                            clock=lambda: _now(ctx))


def _send_allowed_now(ctx, profile_at_start):
    """送信許可の照合器。保存先をゲート自身が実行の直前に読み直して検証する。

    許可の取消し・設定版の変更・adapter/billing の変更は、事前に取得した
    状態ではなく最新の状態で見る (P0-03)。呼出側の判定関数ではなく
    ``ConsentAuthority`` を渡す (P0-02)。設定版が開始時と違えば設定なし (拒否)。"""
    def provider():
        saved = _load_profile(ctx["store"])
        if saved is None or saved.get("revision") != \
                (profile_at_start or {}).get("revision"):
            return None
        return saved
    return ctx["consent"].ConsentAuthority(
        ctx["store"], provider, user_id=str(ctx.get("scope") or ""),
        clock=lambda: _now(ctx))


def _supported_efforts_map(ctx):
    registry = _make_registry(ctx)
    if registry is None:
        return {}
    out = {}
    for aid in registry.ids():
        entry = registry.get(aid)
        # PRE-C11: 対応思考量が不明な adapter は None で明示し、
        # effort=None でも外部実行を保留させる (省略して許可しない)。
        out[aid] = (tuple(entry.supported_efforts)
                    if entry is not None
                    and entry.supported_efforts is not None else None)
    return out


# 工程実行の停止対象 (分野) の正本は、信頼できるホストが渡す値 (run_operation の
# stop_domain / CLI の --stop-domain)。入力JSONの domain / skill は採用しない
# (省略・別名の自己申告で分野停止を回避できるため。Astra第6回前監査 P0-4)。
# ホストが渡さないときは固定の既定分野で、停止装置があれば対象不明にはならない。
DEFAULT_STAGE_STOP_DOMAIN = "model_setup"


def _make_workflow(ctx, profile, *, domain="", skill=""):
    """ワークフロー。外部実行は send 許可と確認済み状態がそろうまで不可。

    停止対象はホスト指定 (ctx) だけから解決する。呼出側の domain / skill 引数は
    ホスト内部の呼出専用で、入力JSONからは渡さない。"""
    from agent_large.safety.killswitch import KillSwitch
    workflow_cls = ctx["workflow"].StageWorkflow
    store = ctx["store"]
    vm_generation_fn = getattr(store, "vm_generation", None)
    generation = vm_generation_fn() if callable(vm_generation_fn) else 0
    killswitch = ctx.get("killswitch")
    if killswitch is None and ctx.get("root") is not None:
        killswitch = KillSwitch(Path(ctx["root"]) / "private")
    return workflow_cls(
        copy.deepcopy(profile),
        executors=dict(ctx.get("executors") or {}),
        runtime=_runtime_map(ctx, profile),
        host=None, audit=[],
        pending_store=store,
        send_approved=_send_allowed_now(ctx, profile),
        identity_check=_identity_check(ctx, profile),
        now_fn=lambda: _now(ctx),
        user_id=str(ctx.get("scope") or ""),
        vm_generation=generation,
        journal=_journal_for(ctx),
        killswitch=killswitch,
        pool=ctx.get("pool"),
        supported_efforts=_supported_efforts_map(ctx),
        # 前工程の完了証拠が無い (未記録・期限切れ含む) 後工程は始めない (P0-05)
        strict_order=True,
        domain=str(domain or ctx.get("stop_domain")
                   or DEFAULT_STAGE_STOP_DOMAIN),
        skill=str(skill or ctx.get("stop_skill") or ""),
        require_stop_target=(killswitch is not None),
        generation_check=(lambda: vm_generation_fn() == generation)
        if callable(vm_generation_fn) else None)


def _workflow_outcome(ctx, outcome, current, *, fallback_reason):
    data = _as_dict(outcome)
    if not isinstance(data, dict):
        data = {"output": data}
    status = str(data.get("status") or data.get("state") or "").lower()
    reason = str(data.get("reason_code") or data.get("reason") or "")
    reason_lower = reason.lower()
    revision = _revision_of(data, current)
    roles = _roles_of(data, current)
    if status in ("ok", "completed", "complete", "success", "succeeded",
                  "done") or (data.get("ok") is True):
        return _ok(reason or "completed", revision=revision, roles=roles,
                   result=_scrub(data),
                   next_actions=["continue_to_next_stage"])
    if reason_lower == "unknown_result" or status == "unknown_result":
        return _held("unknown_result", revision=revision, roles=roles,
                     result=_scrub(data),
                     next_actions=["reconcile_before_any_resend"])
    if reason_lower == "pending_host" or status == "pending_host":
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
    if target is not None and target != muse_target \
            and exthold.external_held():
        # 公開版は外部実行をコード上で保留する (Astra第5回 C-1)。実行器の注入の
        # 有無にかかわらず、ワークフロー・利用枠・ジャーナルへ進まず0回しか呼ばない。
        result, code = _workflow_outcome(
            ctx, {"status": "held", "reason_code": exthold.HOLD_REASON,
                  "role": role, "job_id": job_id, "called": False},
            current, fallback_reason=exthold.HOLD_REASON)
        result.setdefault("job_id", job_id)
        result.setdefault("role", role)
        result["next_actions"] = [
            "external_execution_is_held_in_this_release",
            "assign_the_stage_to_muse_or_wait"]
        return result, code
    stage_error = None
    try:
        # 入力JSONの domain / skill は停止対象に使わない (ホスト指定が正本)。
        workflow = _make_workflow(ctx, current)
        outcome = _call(workflow.run_stage, role, prompt,
                        job_id=job_id, override=override,
                        diff_id=payload.get("diff_id") or "",
                        stage_id=payload.get("stage_id") or role,
                        input_digest=payload.get("input_digest") or "",
                        data_tags=payload.get("data_tags"))
    except Exception as exc:
        # 保留記録の保存失敗などを通常の pending_host に偽装しない (R06)。
        outcome = None
        stage_error = exc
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
    if stage_error is not None:
        return _result("error", "stage_store_error", EXIT_INTERNAL,
                       revision=_revision_of(current),
                       roles=_roles_of(current), role=role,
                       target=target, job_id=job_id,
                       error=type(stage_error).__name__,
                       next_actions=["inspect_error_and_storage_before_retry"])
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
        # resume は受領と照合だけに限定する。結果が無くても run_stage へ
        # 進まない (P0-05: 工程実行への分岐を削除)。
        return _held("pending_host", revision=_revision_of(current),
                     roles=_roles_of(current),
                     job_id=payload.get("job_id"),
                     next_actions=["provide_host_result_to_resume"])
    answer = host_result
    request_id = payload.get("request_id")
    if isinstance(host_result, dict):
        answer = None
        for key in ("answer", "output", "text"):
            if key in host_result:
                answer = host_result[key]
                break
        request_id = request_id or host_result.get("request_id")
    # 回答は文字列だけを有効とする。偽値・配列・数値などを JSON 文字列化して
    # 有効な回答にしない (P0-05)。受領せず、保留記録も消費しない。
    if not isinstance(answer, str) or not answer.strip():
        return _held("invalid_answer", revision=_revision_of(current),
                     roles=_roles_of(current),
                     job_id=payload.get("job_id"),
                     next_actions=["provide_a_text_answer_to_resume"])
    workflow = _make_workflow(ctx, current)
    resume = getattr(workflow, "resume_host_result", None)
    if not callable(resume):
        return _held("pending_host", revision=_revision_of(current),
                     roles=_roles_of(current),
                     next_actions=["host_result_cannot_be_resumed_here"])
    role = payload.get("role") or payload.get("stage_id")
    # 再開は記録の照合・更新だけで、外部実行へは一切進まない (P0-05)。
    # 保留記録が無い旧方式 (プロンプト再送での再構成) は受け付けない:
    # 照合目的の再開が run_stage を呼ぶと、実行器接続時に外部実行になり得る。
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
    # 既存設定がある場合の取込は expected_revision が必須 (受入14)。
    _check_base_revision(ctx, current, validated, payload)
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
    # 探索の前に単回の許可を原子的に取得する。同時実行・取消しと競合したら
    # 何も探索しない (許可の二重使用を防ぐ)。
    claim = getattr(consent, "claim_grant", None)
    if callable(claim) and not claim(ctx["store"], profile, grant["id"],
                                     now=_now(ctx)):
        return _held("probe_not_approved", revision=_revision_of(profile),
                     roles=_roles_of(profile),
                     detection=_detection_block(ctx, profile),
                     next_actions=["ask_user_for_local_probe_consent"])
    registry = _make_registry(ctx)
    registered = registry.ids() if registry is not None else []
    saved = ctx["discovery"].detect_clis(
        ctx["store"], profile,
        consent_targets=grant.get("targets") or (),
        consent_id=grant.get("id"), root=ctx["root"],
        path_env=ctx.get("path_env"), registered_adapters=registered,
        now=_now(ctx))
    if not callable(claim):
        consent.consume_grant(ctx["store"], grant["id"])  # 旧型: 1回限り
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
                  runtime=None, now=None, path_env=None,
                  stop_domain="", stop_skill=""):
    """Python関数からも呼べる入口。(結果dict, 終了コード) を返す。

    ``host_consent`` はホストが本人の発言を受けて組み立てる argv 相当
    (``kind:target,...`` のリスト)。stdin JSON の自己申告では許可は
    生まれない。``registry`` / ``executors`` / ``runtime`` は実接続を
    持つホスト環境からの注入用で、既定は未登録・未確認。
    ``stop_domain`` / ``stop_skill`` は工程実行の停止対象 (ホストが決める。
    入力JSONの domain / skill は採用しない)。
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
           "path_env": path_env,
           "stop_domain": str(stop_domain or ""),
           "stop_skill": str(stop_skill or "")}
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
    parser.add_argument(
        "--stop-domain", default="",
        help="工程実行の停止対象の分野 (ホストが決める。入力JSONの domain は"
             "採用しない。既定: model_setup)")
    parser.add_argument("--stop-skill", default="",
                        help="工程実行の停止対象のスキル (ホストが決める)")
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
                                 host_consent=args.host_consent,
                                 stop_domain=args.stop_domain,
                                 stop_skill=args.stop_skill)
    result = {"operation": args.operation, "scope": args.scope, **result}
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
