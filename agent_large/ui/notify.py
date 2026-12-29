"""UIX-01 分野別通知振り分け。

睡眠中は通知しない（朝まとめへ回す）。ただし障害（分野停止）は
朝報告最上段行きとして分ける（事前レビュー修正D）。分野ごとに
即時／ダイジェスト／無効 の設定を持てる。送信自体はしない（振り分けのみ）。
"""
from __future__ import annotations

from dataclasses import dataclass

from .dashboard import DOMAIN_IDS, DOMAIN_LABELS

MODES = ("immediate", "digest", "off")
SEVERITIES = ("info", "important", "failure")


@dataclass
class Notification:
    domain: str
    title: str
    severity: str = "info"  # info / important / failure
    body: str = ""


def route_notifications(
    items: list[Notification],
    prefs: dict[str, str] | None = None,
    sleeping: bool = False,
) -> dict:
    """通知を immediate / digest / morning_top / dropped へ振り分ける。

    - failure は睡眠中でも morning_top（朝報告最上段）へ。起こしはしない。
    - sleeping 中は immediate を出さず digest へ回す。
    - prefs が off の分野は dropped（failure だけは morning_top を優先）。
    - 未知分野は dropped に理由付きで入れる（黙って捨てない）。
    """
    prefs = prefs or {}
    for domain, mode in prefs.items():
        if mode not in MODES:
            raise ValueError(f"unknown notify mode for {domain}: {mode}")
    buckets: dict[str, list[dict]] = {
        "immediate": [], "digest": [], "morning_top": [], "dropped": [],
    }
    for n in items:
        entry = {
            "domain": n.domain,
            "domain_label": DOMAIN_LABELS.get(n.domain, n.domain),
            "title": n.title,
            "severity": n.severity,
            "body": n.body,
        }
        if n.domain not in DOMAIN_IDS:
            buckets["dropped"].append({**entry, "reason": "unknown_domain"})
        elif n.severity == "failure":
            buckets["morning_top"].append(entry)
        elif prefs.get(n.domain, "digest") == "off":
            buckets["dropped"].append({**entry, "reason": "domain_off"})
        elif sleeping:
            buckets["digest"].append(entry)
        elif prefs.get(n.domain, "digest") == "immediate" or n.severity == "important":
            buckets["immediate"].append(entry)
        else:
            buckets["digest"].append(entry)
    return {**buckets, "counts": {k: len(v) for k, v in buckets.items()}}
