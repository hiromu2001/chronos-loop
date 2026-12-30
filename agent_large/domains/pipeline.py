"""実設定ファイル → 7分野アダプタ → 提案 → 表示用データ (R14)。

``config/domains.local.json`` を読み (欠落・不正は例外。汎用設定で継続しない)、
分野ごとの観測入力から提案を作り、一覧画面・朝夜ダイジェストへ渡せる形にする。
閾値を設定ファイルで変えると、同じ入力でも提案と表示が変わる。
送信・実行はしない (提案とゲート判定までの純粋関数)。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .adapters import DOMAIN_IDS, canonical_domain_id
from .base import ActionProposal
from .config_loader import DomainConfig, load_domain_config


def propose_from_config(config: DomainConfig | str | Path,
                        inputs: Mapping[str, Mapping[str, Any]]
                        ) -> list[ActionProposal]:
    """config (検証済み DomainConfig またはファイルパス) と分野別の生入力から提案を作る。

    未知の分野IDは拒否する (黙って捨てない)。順序は 優先度の降順→分野→行動。
    """
    cfg = config if isinstance(config, DomainConfig) else load_domain_config(config)
    adapters = cfg.adapters()
    out: list[ActionProposal] = []
    for domain, raw in inputs.items():
        domain_id = canonical_domain_id(domain)
        if domain_id not in DOMAIN_IDS:
            raise ValueError(f"未知の分野: {domain}")
        adapter = adapters[domain_id]
        out.extend(adapter.propose(adapter.normalize(raw)))
    out.sort(key=lambda p: (-p.priority, p.domain, p.action))
    return out


def proposals_for_display(proposals: list[ActionProposal]) -> list[dict]:
    """一覧画面・ダイジェスト用の素の dict。ペイロード本文は含めない。"""
    return [{"domain": p.domain, "action": p.action, "rationale": p.rationale,
             "priority": p.priority, "gate": p.gate.decision}
            for p in proposals]
