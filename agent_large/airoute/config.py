"""AIR-01 設定駆動ルーティング設定 (routing-policy)。

モデル名・エフォート・フォールバック順はコードに埋め込まず、辞書または
YAML ファイルで差し替える (ホットリロード対応は router.Router.reload_policy)。
固有名詞・認証情報はここに置かない。Private Overlay 側の設定で注入する。
事前レビュー修正K: 未確認モデルIDは設定だけを直して照合できるよう、
verify_model_ids() がカタログ (CLI 照合結果の注入) と突き合わせる。
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path

EFFORTS = ("low", "medium", "high", "xhigh", "max")
# judge_chain_order へ流してよい既定のタスク種別 (それ以外は task_routes に必須)
DEFAULT_TASK_KINDS = ("", "operational_judgment", "crossing_pre_review")
GLOBAL_MODES = ("aggressive", "balanced", "conserve")


class ConfigError(ValueError):
    """設定が不正 (参照切れ・重複・未知エフォート等)。"""


@dataclass(frozen=True)
class ModelSpec:
    """1 モデル分の設定。cli/model は実行器側が解釈する識別子のみ。"""

    key: str
    cli: str = ""
    model: str = ""
    effort: str | None = "medium"   # None = 指定なし
    limit_file: str = ""          # 上限解除時刻ファイル (任意、Private 側パス)
    min_remaining_pct: float | None = None      # 通常フロア (%)
    emergency_min_pct: float | None = None      # 緊急フロア (%)
    daily_soft_cap: int | None = None
    expiry_frontload_hours: float = 48.0
    quota_group: str = ""         # 同じ契約・利用枠を共有するモデルの管理単位

    @classmethod
    def from_dict(cls, key: str, raw: dict) -> "ModelSpec":
        if not isinstance(raw, dict):
            raise ConfigError(f"models.{key} は辞書であること")
        if "effort" in raw and raw["effort"] is None:
            effort = None  # 思考量「指定なし」は medium に変換しない (引数を省略)
        else:
            effort = str(raw.get("effort", "medium")).lower()
            if effort not in EFFORTS:
                raise ConfigError(
                    f"models.{key}.effort 未知: {effort!r} (許容 {EFFORTS})")
        return cls(
            key=key,
            cli=str(raw.get("cli", "")),
            model=str(raw.get("model", "")),
            effort=effort,
            limit_file=str(raw.get("limit_file", "")),
            min_remaining_pct=_opt_float(raw, "min_remaining_pct", key),
            emergency_min_pct=_opt_float(raw, "emergency_min_pct", key),
            daily_soft_cap=(int(raw["daily_soft_cap"])
                            if raw.get("daily_soft_cap") is not None else None),
            expiry_frontload_hours=float(raw.get("expiry_frontload_hours", 48.0)),
            quota_group=str(raw.get("quota_group", "") or ""),
        )


def _opt_float(raw: dict, name: str, key: str) -> float | None:
    v = raw.get(name)
    if v is None:
        return None
    v = float(v)
    if not 0.0 <= v <= 100.0:
        raise ConfigError(f"models.{key}.{name} は 0..100: {v}")
    return v


@dataclass(frozen=True)
class TaskRoute:
    """タスク種別ごとの経路。chain があれば判定連鎖として使う。"""

    chain: tuple[str, ...] = ()
    primary: str = ""
    fallback: str = ""
    reviewer: str = ""
    required: str = ""   # 越境前審査など、代替不可の必須モデル

    def ordered(self) -> tuple[str, ...]:
        if self.chain:
            return self.chain
        out = [m for m in (self.primary, self.fallback) if m]
        return tuple(dict.fromkeys(out))


@dataclass
class RoutingPolicy:
    version: int = 1
    global_mode: str = "balanced"
    judge_chain_order: tuple[str, ...] = ()
    models: dict[str, ModelSpec] = field(default_factory=dict)
    task_routes: dict[str, TaskRoute] = field(default_factory=dict)

    def chain_for(self, task_kind: str = "", *, crossing: bool = False) -> tuple[str, ...]:
        route = self.task_routes.get(task_kind)
        if route is not None and route.ordered():
            return route.ordered()
        # 既定の判定連鎖を使ってよいのは既定の種別だけ。未定義の工程を
        # 標準の審査経路へ流さない (P0-02)。
        if self.judge_chain_order and task_kind in DEFAULT_TASK_KINDS:
            return self.judge_chain_order
        raise ConfigError(f"経路が未定義: task_kind={task_kind!r}")

    def required_for(self, task_kind: str = "", *, crossing: bool = False) -> str:
        route = self.task_routes.get(task_kind)
        if route is not None and route.required:
            return route.required
        if crossing and self.judge_chain_order:
            # 越境は判定連鎖の最上位が必須 (下位で代替しない)
            return self.judge_chain_order[0]
        return ""

    def with_overrides(self, raw: dict) -> "RoutingPolicy":
        """辞書の差分を重ねた新ポリシーを返す (設定変更のみで切替)。"""
        merged = policy_to_dict(self)
        _deep_merge(merged, copy.deepcopy(raw))
        return policy_from_dict(merged)


def _deep_merge(base: dict, over: dict) -> dict:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def _model_to_dict(k: str, m: "ModelSpec") -> dict:
    d = {f: getattr(m, f) for f in
         ("cli", "model", "effort", "limit_file", "min_remaining_pct",
          "emergency_min_pct", "daily_soft_cap", "expiry_frontload_hours",
          "quota_group")
         if getattr(m, f) not in (None, "")}
    if m.effort is None:
        d["effort"] = None  # 指定なしを保つ (往復で medium に戻さない)
    return d


def policy_to_dict(policy: RoutingPolicy) -> dict:
    return {
        "version": policy.version,
        "global_mode": policy.global_mode,
        "judge_chain_order": list(policy.judge_chain_order),
        "models": {k: _model_to_dict(k, m) for k, m in policy.models.items()},
        "task_routes": {k: {f: (list(getattr(r, f)) if f == "chain" else getattr(r, f))
                            for f in ("chain", "primary", "fallback", "reviewer", "required")
                            if getattr(r, f)}
                        for k, r in policy.task_routes.items()},
    }


def policy_from_dict(raw: dict) -> RoutingPolicy:
    if not isinstance(raw, dict):
        raise ConfigError("ポリシーは辞書であること")
    mode = str(raw.get("global_mode", "balanced"))
    if mode not in GLOBAL_MODES:
        raise ConfigError(f"global_mode 未知: {mode!r} (許容 {GLOBAL_MODES})")
    models_raw = raw.get("models") or {}
    if not isinstance(models_raw, dict) or not models_raw:
        raise ConfigError("models が空")
    models = {str(k): ModelSpec.from_dict(str(k), v) for k, v in models_raw.items()}

    def check_refs(names, where: str) -> tuple[str, ...]:
        names = tuple(str(n) for n in (names or ()))
        if len(set(names)) != len(names):
            raise ConfigError(f"{where} に重複: {names}")
        for n in names:
            if n not in models:
                raise ConfigError(f"{where} の参照先モデル未定義: {n!r}")
        return names

    chain = check_refs(raw.get("judge_chain_order"), "judge_chain_order")
    routes: dict[str, TaskRoute] = {}
    for kind, r in (raw.get("task_routes") or {}).items():
        if not isinstance(r, dict):
            raise ConfigError(f"task_routes.{kind} は辞書であること")
        route = TaskRoute(
            chain=check_refs(r.get("chain"), f"task_routes.{kind}.chain"),
            primary=str(r.get("primary", "")),
            fallback=str(r.get("fallback", "")),
            reviewer=str(r.get("reviewer", "")),
            required=str(r.get("required", "")),
        )
        check_refs([m for m in (route.primary, route.fallback,
                                route.reviewer, route.required) if m],
                   f"task_routes.{kind}")
        if not route.ordered() and not route.required:
            raise ConfigError(f"task_routes.{kind} に経路がない")
        routes[str(kind)] = route
    if not chain and not routes:
        raise ConfigError("judge_chain_order か task_routes のどちらかが必要")
    return RoutingPolicy(version=int(raw.get("version", 1)), global_mode=mode,
                         judge_chain_order=chain, models=models, task_routes=routes)


def load_policy(source) -> RoutingPolicy:
    """辞書 / YAML・JSON ファイルパス / YAML・JSON 文字列から読む。"""
    if isinstance(source, RoutingPolicy):
        return source
    if isinstance(source, dict):
        return policy_from_dict(source)
    text = Path(source).read_text(encoding="utf-8") if _looks_like_path(source) else str(source)
    return policy_from_dict(_parse_yaml_or_json(text))


def _looks_like_path(source) -> bool:
    return isinstance(source, (str, Path)) and "\n" not in str(source) \
        and Path(source).suffix in (".yaml", ".yml", ".json")


def _parse_yaml_or_json(text: str) -> dict:
    try:
        import yaml  # type: ignore
    except ImportError:
        try:
            return json.loads(text)  # JSON は YAML の部分集合として受理
        except ValueError:
            raise ConfigError(
                "YAML形式の設定には PyYAML が必要です"
                "（pip install 'chronos-loop[yaml]'）。"
                "JSON形式の設定は PyYAML なしで使えます") from None
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ConfigError("設定ファイルの最上位は辞書であること")
    return data


def default_policy_dict() -> dict:
    """判定連鎖 tier1→tier2→tier3 の既定例。実モデルIDは Private 設定で上書きする。"""
    return {
        "version": 2,
        "global_mode": "aggressive",
        "judge_chain_order": ["tier1", "tier2", "tier3"],
        "models": {
            "tier1": {"cli": "codex", "model": "tier1", "effort": "high"},
            "tier2": {"cli": "agy", "model": "tier2", "effort": "high",
                       "min_remaining_pct": 30, "emergency_min_pct": 10},
            "tier3": {"cli": "claude", "model": "tier3", "effort": "high",
                     "daily_soft_cap": 2},
            "sonnet": {"cli": "claude", "model": "sonnet", "effort": "medium"},
            "tier4": {"cli": "agy", "model": "tier4", "effort": "high",
                     "min_remaining_pct": 10},
        },
        "task_routes": {
            "operational_judgment": {"chain": ["tier1", "tier2", "tier3"]},
            "crossing_pre_review": {"chain": ["tier1", "tier2", "tier3"],
                                    "required": "tier1"},
            "standard_coding_tests": {"primary": "sonnet", "fallback": "tier3"},
            "japanese_public_polish": {"primary": "tier4", "fallback": "tier2"},
        },
    }


def default_policy() -> RoutingPolicy:
    return policy_from_dict(default_policy_dict())


def verify_model_ids(policy: RoutingPolicy, catalog) -> list[dict]:
    """事前レビュー修正K: 設定のモデルIDを実カタログと照合する。

    catalog: {cli: [model_id, ...]} または model_id の集合。
    不一致は設定ファイルだけを直す前提で、設計変更は求めない。
    """
    problems: list[dict] = []
    for spec in policy.models.values():
        if not spec.model:
            problems.append({"model_key": spec.key, "cli": spec.cli, "model": "",
                             "problem": "model_id_missing"})
            continue
        if isinstance(catalog, dict):
            known = catalog.get(spec.cli)
            if known is None:
                problems.append({"model_key": spec.key, "cli": spec.cli,
                                 "model": spec.model, "problem": "cli_not_in_catalog"})
                continue
        else:
            known = catalog
        if spec.model not in set(known):
            problems.append({"model_key": spec.key, "cli": spec.cli,
                             "model": spec.model, "problem": "model_id_not_found",
                             "fix": "config_only"})
    return problems
