"""共通の分野設定ローダー（R14）。

``config/domains.local.json`` を一度だけ読み、7分野の正規ID・別名正規化後の
重複・未知ID・未知設定・不正な閾値を検査してからアダプタへ渡す。
実装が参照しない閾値を「有効」と表示しないため、未知キーは黙って無視せず
移行案内付きで拒否する。設定不正時に汎用設定へ勝手にフォールバックしない。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .adapters import DOMAIN_IDS, all_adapters, canonical_domain_id


class DomainConfigError(ValueError):
    """分野設定が不正（未知ID・重複・未知閾値・範囲外など）。"""


# 各アダプタが実際に参照する閾値だけを許可する。
# 値: (下限, 上限)。None は片側無制限。factors だけ辞書型。
THRESHOLD_SPECS: dict[str, dict[str, tuple[float | None, float | None]]] = {
    "research": {
        "score_min": (None, None),
        "score_max": (None, None),
        "target_rank_fraction": (0.0, 1.0),
        "experiments_capacity_per_day": (0.0, None),  # 0 は下で別途拒否（正）
    },
    "study": {
        "drift_tolerance": (0.0, 1.0),
        "capacity_units_per_day": (0.0, None),
        "pass_threshold": (0.0, 1.0),
    },
    "routine": {
        "amount_floor": (0.0, None),
        "amount_ceiling": (0.0, None),
        "secondary_target": (0.0, None),
        "trend_tolerance": (0.0, None),
    },
    "schedule": {
        "min_block_minutes": (0.0, None),
        "min_sleep_minutes": (0.0, 1440.0),
    },
    # dev アダプタは閾値を参照しない。旧例の notify_threshold / budget は
    # 効果が無かったため例から外し、既存設定には移行案内を出す。
    "dev": {},
    "hobby": {
        "budget": (0.0, None),
        "notify_threshold": (0.0, None),
    },
    "career": {
        "max_level": (0.0, None),
    },
}
_POSITIVE_KEYS = {"experiments_capacity_per_day", "capacity_units_per_day",
                  "max_level"}
_LEGACY_UNUSED = {
    ("dev", "notify_threshold"): "dev アダプタは notify_threshold を参照しません。"
    "設定から削除してください（hobby の notify_threshold は有効です）",
    ("dev", "budget"): "dev アダプタは budget を参照しません。"
    "設定から削除してください（hobby の budget は有効です）",
}
_ENTRY_KEYS = {"id", "label", "description", "thresholds"}
_TOP_KEYS = {"domains", "_comment"}


def default_domain_config_dict() -> dict:
    """初回セットアップ用の汎用設定（config/domains.example.json と同内容）。"""
    return {
        "_comment": "Generic example. Edit labels and thresholds for your "
                    "own use; this file is local and is not published.",
        "domains": [
            {"id": "research", "label": "研究",
             "description": "Experiments, papers, and analysis work.",
             "thresholds": {"score_min": 0.0, "score_max": 1.0,
                            "experiments_capacity_per_day": 3}},
            {"id": "study", "label": "学習",
             "description": "Courses, exams, and review cycles.",
             "thresholds": {"drift_tolerance": 0.05,
                            "capacity_units_per_day": 4,
                            "pass_threshold": 0.6}},
            {"id": "routine", "label": "日常",
             "description": "Recurring daily habits and their records.",
             "thresholds": {"amount_floor": 100.0, "amount_ceiling": 200.0,
                            "secondary_target": 50.0, "trend_tolerance": 2.0}},
            {"id": "schedule", "label": "予定",
             "description": "Calendar, fixed events, and time blocks.",
             "thresholds": {"min_block_minutes": 30,
                            "min_sleep_minutes": 420}},
            {"id": "dev", "label": "個人開発",
             "description": "Personal software projects.",
             "thresholds": {}},
            {"id": "hobby", "label": "趣味",
             "description": "Creative and leisure activities.",
             "thresholds": {"budget": 5}},
            {"id": "career", "label": "キャリア",
             "description": "Applications, interviews, and skill levels.",
             "thresholds": {"max_level": 5, "factors": {"skill_a": 2.0}}},
        ],
    }


@dataclass(frozen=True)
class DomainConfig:
    """検証済み分野設定。labels / thresholds は正規IDで引く。"""

    labels: Mapping[str, str]
    thresholds: Mapping[str, Mapping[str, Any]]
    descriptions: Mapping[str, str]

    def adapters(self) -> dict:
        """id -> thresholds を all_adapters へ渡した7分野アダプタ。"""
        return all_adapters({d: dict(self.thresholds[d]) for d in DOMAIN_IDS})

    def label(self, domain_id: str) -> str:
        return self.labels.get(canonical_domain_id(domain_id), domain_id)


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(v)


def _validate_thresholds(domain_id: str, raw: Any) -> dict:
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise DomainConfigError(f"{domain_id}.thresholds は辞書であること")
    specs = THRESHOLD_SPECS[domain_id]
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if domain_id == "career" and key == "factors":
            if not isinstance(value, Mapping) or not value:
                raise DomainConfigError(
                    "career.thresholds.factors は空でない辞書であること")
            factors = {}
            for fk, fv in value.items():
                if not isinstance(fk, str) or not fk:
                    raise DomainConfigError("career factors のキーは文字列であること")
                if not _is_number(fv) or fv < 0:
                    raise DomainConfigError(
                        f"career.thresholds.factors.{fk} は非負の有限数であること")
                factors[fk] = float(fv)
            out[key] = factors
            continue
        if key not in specs:
            hint = _LEGACY_UNUSED.get((domain_id, key))
            allowed = ", ".join(sorted(specs)) or "（なし）"
            raise DomainConfigError(
                f"未知の閾値 {domain_id}.thresholds.{key} は使われません。"
                + (hint + "。" if hint else "")
                + f"許可されるキー: {allowed}")
        if not _is_number(value):
            raise DomainConfigError(
                f"{domain_id}.thresholds.{key} は有限の数値であること: {value!r}")
        lo, hi = specs[key]
        if lo is not None and value < lo:
            raise DomainConfigError(
                f"{domain_id}.thresholds.{key} は {lo} 以上であること: {value}")
        if hi is not None and value > hi:
            raise DomainConfigError(
                f"{domain_id}.thresholds.{key} は {hi} 以下であること: {value}")
        if key in _POSITIVE_KEYS and value <= 0:
            raise DomainConfigError(
                f"{domain_id}.thresholds.{key} は正であること: {value}")
        out[key] = value
    # 分野内の大小関係
    if domain_id == "research" and "score_min" in out and "score_max" in out \
            and out["score_min"] > out["score_max"]:
        raise DomainConfigError("research score_min は score_max 以下であること")
    if domain_id == "routine" and "amount_floor" in out \
            and "amount_ceiling" in out \
            and out["amount_floor"] > out["amount_ceiling"]:
        raise DomainConfigError("routine amount_floor は amount_ceiling 以下であること")
    return out


def parse_domain_config(raw: Any) -> DomainConfig:
    """辞書形式の分野設定を検証する。不正なら DomainConfigError。"""
    if not isinstance(raw, Mapping):
        raise DomainConfigError("分野設定の最上位は辞書であること")
    unknown_top = set(raw) - _TOP_KEYS
    if unknown_top:
        raise DomainConfigError(f"未知の最上位キー: {sorted(unknown_top)}")
    domains = raw.get("domains")
    if not isinstance(domains, list) or not domains:
        raise DomainConfigError("domains は空でない配列であること")
    labels: dict[str, str] = {}
    thresholds: dict[str, dict] = {}
    descriptions: dict[str, str] = {}
    seen_raw: dict[str, str] = {}
    for i, entry in enumerate(domains):
        if not isinstance(entry, Mapping):
            raise DomainConfigError(f"domains[{i}] は辞書であること")
        unknown = set(entry) - _ENTRY_KEYS
        if unknown:
            raise DomainConfigError(
                f"domains[{i}] の未知キー: {sorted(unknown)}"
                f"（許可: {sorted(_ENTRY_KEYS)}）")
        raw_id = entry.get("id")
        if not isinstance(raw_id, str) or not raw_id:
            raise DomainConfigError(f"domains[{i}].id は文字列であること")
        domain_id = canonical_domain_id(raw_id)
        if domain_id not in DOMAIN_IDS:
            raise DomainConfigError(
                f"未知の分野ID: {raw_id!r}（正規ID: {', '.join(DOMAIN_IDS)}。"
                "分野の追加・改名にはコード変更が必要です）")
        if domain_id in labels:
            raise DomainConfigError(
                f"分野IDが重複しています: {seen_raw[domain_id]!r} と {raw_id!r} "
                f"はどちらも正規ID {domain_id!r} です")
        label = entry.get("label")
        if not isinstance(label, str) or not label.strip():
            raise DomainConfigError(f"{domain_id}.label は空でない文字列であること")
        description = entry.get("description", "")
        if not isinstance(description, str):
            raise DomainConfigError(f"{domain_id}.description は文字列であること")
        seen_raw[domain_id] = raw_id
        labels[domain_id] = label
        descriptions[domain_id] = description
        thresholds[domain_id] = _validate_thresholds(
            domain_id, entry.get("thresholds", {}))
    missing = [d for d in DOMAIN_IDS if d not in labels]
    if missing:
        raise DomainConfigError(
            f"分野設定に不足があります: {missing}（7分野すべてが必要です）")
    return DomainConfig(labels=labels, thresholds=thresholds,
                        descriptions=descriptions)


def load_domain_config(path: str | Path) -> DomainConfig:
    """JSON 設定ファイルを読み検証する。欠落・不正は例外（汎用継続しない）。"""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise DomainConfigError(f"分野設定ファイルがありません: {p}") from None
    except OSError as exc:
        raise DomainConfigError(f"分野設定を読めません: {p}: {exc}") from exc
    try:
        raw = json.loads(text, parse_constant=_reject_constant)
    except ValueError as exc:
        raise DomainConfigError(f"分野設定JSONが不正です: {p}: {exc}") from exc
    return parse_domain_config(raw)


def _reject_constant(name: str):
    raise ValueError(f"non-finite JSON constant: {name}")
