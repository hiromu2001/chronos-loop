"""SAF-01 実行直前の承認強制。

外部効果のある実行(effect_fn / 実行器の呼び出し)の直前に、共通ゲートを必ず通す。
- action を渡さない外部効果実行は拒否(gate_required)。
- HARD_DENY は常に拒否。HOLD は束縛トークン(操作・宛先・内容)一致で1回だけ通過。
- ゲート対象でないローカル実行(external_effect=False かつ action なし)は従来どおり。
"""
from __future__ import annotations

from ..contracts.types import GATE_ALLOW, GATE_DENY, GATE_HOLD, GateResult
from .gate import GateConfig
from .tokens import ApprovalTokenStore, authorize


def check_before_effect(gate_action=None, *, external_effect: bool = False,
                        store: ApprovalTokenStore | None = None, token: str = "",
                        config: GateConfig | None = None,
                        now: float | None = None,
                        consume: bool = True) -> tuple[bool, str, GateResult | None]:
    """(実行してよいか, 状態名, ゲート結果)。状態名は run 返り値の status に使う。

    ゲート未指定かつ外部効果でなければ (True, "not_gated", None)。
    consume=False は事前確認のみで承認を消費しない（重複・実行器なし・
    予算不足で未実行のまま承認を失わないため）。新規実行の直前に
    consume=True で確定する。"""
    if gate_action is None:
        if external_effect:
            return False, "gate_required", None
        return True, "not_gated", None
    result = authorize(gate_action, store, token, config, now, consume=consume)
    if result.decision == GATE_ALLOW:
        return True, "gate_allowed", result
    if result.decision == GATE_DENY:
        return False, "gate_denied", result
    return False, "gate_hold", result


__all__ = ["check_before_effect", "peek_before_effect", "GATE_HOLD"]


def peek_before_effect(gate_action=None, *, external_effect: bool = False,
                       store: ApprovalTokenStore | None = None, token: str = "",
                       config: GateConfig | None = None,
                       now: float | None = None) -> tuple[bool, str, GateResult | None]:
    """承認を消費しない事前確認。"""
    return check_before_effect(gate_action, external_effect=external_effect,
                               store=store, token=token, config=config,
                               now=now, consume=False)
